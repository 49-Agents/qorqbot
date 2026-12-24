"""Same-origin owner routes and scoped hook routes over the real application."""

import json
from dataclasses import replace
from datetime import date
import logging
import queue
import re
import threading
import time
import uuid
from functools import partial
from types import MappingProxyType

import anyio
from starlette.background import BackgroundTask
from starlette.responses import JSONResponse, Response, StreamingResponse

from qorqut_operations.contracts import DomainError, InvocationOptions, OperationResult, canonical_hash, new_id
from qorqut_operations import local_time
from qorqut_operations.project_lifecycle import owner_may_act
from qorqut_operations.records.locate import RecordLookup
from qorqut_operations.storage.database import REQUEST_TIMING, RequestTiming
from qorqut_operations.storage.repositories import decode_row
from .auth import AuthenticatedPrincipal
from .mcp import own_project, split_options
from .results import failure, response

# Set when the service has been asked to stop (``service/main.py``): an event stream ends at its next turn of the loop instead of
# keeping the server waiting for a browser tab that never closes it.
STOPPING = threading.Event()
_UUID_RE = re.compile(r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}')

# The Table and CRM operations the root route serves: Global tables, and a Table found from its id alone.
GLOBAL_TABLE_ROUTES = frozenset({
    "tables_list", "tables_get", "tables_rows_list", "tables_history", "tables_create", "tables_update",
    "tables_rows_write", "tables_history_retry", "tables_archive",
    # CRM memberships and the Table team discussion serve the Global Table namespace through the same route.
    "crm_entries_list", "crm_entries_add", "crm_entries_update", "crm_entries_remove",
    "tables_thread_get", "tables_comment", "tables_follow"})


class RouteCounters:
    """Process-lifetime (method, route-pattern) request counters for GET /api/root/perf.

    Mutated only from the event loop (never inside `anyio.to_thread.run_sync`),
    so plain dict access is safe without a lock.
    """
    def __init__(self):
        self._rows = {}

    def record(self, method, pattern, *, total_ms, db_ms, units, byte_count, etag=None):
        key = (method, pattern)
        row = self._rows.get(key)
        if row is None:
            row = self._rows[key] = {"method": method, "pattern": pattern, "count": 0,
                "total_ms": 0.0, "max_ms": 0.0, "db_ms": 0.0, "units": 0, "bytes": 0,
                "etag_hits": 0, "etag_misses": 0}
        row["count"] += 1
        row["total_ms"] += total_ms
        row["max_ms"] = max(row["max_ms"], total_ms)
        row["db_ms"] += db_ms
        row["units"] += units
        row["bytes"] += byte_count
        # None (most routes; no ETag declared) leaves both counters at 0 rather
        # than diluting the ratio with routes PR3 never wired.
        if etag == "hit":
            row["etag_hits"] += 1
        elif etag == "miss":
            row["etag_misses"] += 1

    def snapshot(self):
        return sorted(self._rows.values(), key=lambda row: (row["pattern"], row["method"]))

logger = logging.getLogger(__name__)


def unique_object(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("Duplicate JSON key")
        value[key] = item
    return value


def reject_constant(value):
    raise ValueError("Nonfinite JSON number")


def check_body_length(request, limit):
    declared = request.headers.get("content-length")
    if declared is None:
        return
    if not declared.isdecimal():
        raise DomainError("invalid_request", "Content-Length must be a nonnegative integer")
    if int(declared) > limit:
        raise DomainError("payload_too_large", "Request body exceeds its bounded size")


async def read_json(request, *, limit=2 * 1024 * 1024):
    check_body_length(request, limit)
    if request.headers.get("content-type", "").split(";", 1)[0].lower() != "application/json":
        raise DomainError("invalid_request", "This endpoint requires application/json")
    data = bytearray()
    async for part in request.stream():
        data.extend(part)
        if len(data) > limit:
            raise DomainError("payload_too_large", "Request body exceeds its bounded size")
    try:
        value = json.loads(data, object_pairs_hook=unique_object, parse_constant=reject_constant)
    except (ValueError, UnicodeError):
        raise DomainError("invalid_json", "Request body must be valid JSON") from None
    if not isinstance(value, dict):
        raise DomainError("invalid_request", "Request body must be an object")
    return value


def checked_fields(body, allowed, required=()):
    unknown, missing = set(body) - set(allowed), set(required) - set(body)
    if unknown or missing:
        raise DomainError("validation_error", "Request fields are invalid", field_errors={
            **{name: "unknown field" for name in sorted(unknown)}, **{name: "required" for name in sorted(missing)}})


def _etag_for(request, changes, kinds, scope, extra=None):
    """Shared by `revalidated`/`revalidated_async` (handoff PR3, section 4.3).

    The ETag hashes the request's own path and query -- not just a
    caller-supplied label -- so two `?view=` variants of the same route
    never share a tag, plus `scope` and the declared `kinds`' versions from
    the in-memory change feed. Versions are read before any database
    access, so a 304 returns without the caller's real read ever running
    and opens no unit of work. `route_versions` (qorqut/service/changes.py)
    widens the scope lookup for kinds whose bump side cannot always
    attribute one project; skipping that would risk a stale 304, which
    this must never serve. A coarse kind can still cause an unrelated miss
    -- an accepted cost, not a correctness bug. Returns (None, False) if no
    change feed is attached (a bare `Runtime()`, e.g. in a test fixture that
    never wires one): there is nothing to revalidate against, so callers
    must treat that as an unconditional miss with no ETag issued, not guess.
    `extra`, when given, is hashed in as well: what else the read depends on
    that no kind versions (a database version, a file's state, the day).
    """
    if changes is None:
        return None, False
    from qorqut.service.changes import ANY_SCOPE
    versions = changes.route_versions(kinds, scope)
    # `changes.nonce` is minted once per ChangeFeed (a fresh value every
    # service start): version counters restart at zero on every restart, but
    # a browser's ETag cache does not, so without this a tag cached against a
    # previous process's version 0 could false-positive a 304 against this
    # process's own version 0, up until the next real write to that kind.
    tagged = {"path": request.url.path, "query": sorted(request.query_params.items()),
        "scope": "any" if scope is ANY_SCOPE else scope, "versions": sorted(versions.items()),
        "nonce": changes.nonce}
    if extra is not None:
        tagged["extra"] = extra
    tag = 'W/"' + canonical_hash(tagged) + '"'
    hit = request.headers.get("if-none-match") == tag
    request.scope["qorqut.etag"] = "hit" if hit else "miss"
    return tag, hit


def revalidated(request, changes, kinds, scope, produce, extra=None):
    """For a route whose own handler is a plain sync function (compatibility.py
    routes, offloaded to a worker thread in one piece by their caller)."""
    tag, hit = _etag_for(request, changes, kinds, scope, extra)
    if hit:
        return Response(status_code=304, headers={"ETag": tag, "Cache-Control": "no-store"})
    result = produce()
    # An ETag is revalidation-only (handoff 4.3): compatibility.py's plain
    # JSONResponse(...) returns do not set Cache-Control themselves the way
    # transport/results.py's response() does, so this must set it explicitly
    # rather than assume the body is already marked no-store.
    result.headers["Cache-Control"] = "no-store"
    if tag is not None:
        result.headers["ETag"] = tag
    return result


async def revalidated_async(request, changes, kinds, scope, produce, extra=None):
    """For a route whose own handler is `async def` and awaits its own
    `anyio.to_thread.run_sync` calls (this module's routes), where `produce`
    is an async callable rather than a plain one."""
    tag, hit = _etag_for(request, changes, kinds, scope, extra)
    if hit:
        return Response(status_code=304, headers={"ETag": tag, "Cache-Control": "no-store"})
    result = await produce()
    # Every current caller's produce() already goes through transport/results.py's
    # response(), which sets this -- set it here too so the guarantee belongs to
    # this helper's own contract rather than to caller discipline.
    result.headers["Cache-Control"] = "no-store"
    if tag is not None:
        result.headers["ETag"] = tag
    return result


def _byte_range(header, size):
    """``(start, end)`` for one satisfiable ``bytes=`` range, ``"unsatisfiable"``, or None to ignore the header."""
    match = re.fullmatch(r"bytes=(\d*)-(\d*)", (header or "").strip())
    if match is None or match.group(1) == match.group(2) == "":
        return None
    first, last = match.groups()
    if first == "":
        length = int(last)
        return "unsatisfiable" if length == 0 or size == 0 else (max(size - length, 0), size - 1)
    start = int(first)
    end = size - 1 if last == "" else min(int(last), size - 1)
    if start >= size:
        return "unsatisfiable"
    return None if end < start else (start, end)


class HTTPAPI:
    terminals = None  # The TerminalService; composition passes it, and tests that build the object by hand run without one.
    NOT_SET_UP = "This extension is not set up."   # an owner route of an extension that is not ready answers this

    def __init__(self, runtime, authentication, origins, *, compatibility=None, terminals=None):
        self.runtime, self.authentication, self.origins = runtime, authentication, origins
        self.compatibility, self.terminals = compatibility, terminals
        self.route_counters = RouteCounters()
        # The selected extensions' routes are exact keys on the frozen selection; a route grants no authority, the
        # dispatch below still applies its own owner, bearer and origin checks before any handler is called.
        selection = runtime.selection
        self.statuses = selection.error_statuses
        self.guards = selection.operation_guards()
        owner_routes, self.integration_routes, self.agent_routes = selection.routes()
        self.owner_routes = self.guard_extension_routes(owner_routes)

    def require_installation_owner(self, request, actor, *, headers, others):
        """The owner's context for a route that is the owner's dashboard alone: ``headers`` is the refusal when an
        ``Authorization`` header comes with the request, ``others`` the refusal unless the actor is the human installation
        owner."""
        if request.headers.get("authorization") is not None:
            raise DomainError("forbidden", headers)
        context, _ = self.context(actor)
        with self.runtime.database.read() as uow:
            owner = uow.repository("installation").get("service")
        if context.principal_kind != "human" or not owner or owner["owner_principal_id"] != context.principal_id:
            raise DomainError("forbidden", others)
        return context

    def guard_extension_routes(self, routes):
        """``routes`` with each route of an extension that follows the extension contract (loaded from its folder, by
        ``runtime.extension_registry``) wrapped: it is refused when an ``Authorization`` header comes with the request or
        the actor is not the human installation owner, and while the extension is not ``ready`` it answers
        ``operation_unavailable``. The dispatch's own Origin and CSRF checks come before. Routes of today's extensions are
        left as they are."""
        registry = getattr(self.runtime, "extension_registry", None)
        contract = registry.loaded if registry is not None else frozenset()
        guarded = {}
        for key, handler in routes.items():
            path = key[1]
            contract_route = path[:2] == ("root", "extensions") and len(path) > 2 and path[2] in contract
            guarded[key] = self._guarded(path[2], handler) if contract_route else handler
        return MappingProxyType(guarded)

    def _guarded(self, ext_id, handler):
        def allowed(request, actor):
            self.require_installation_owner(request, actor, headers="Extension routes are for the owner's dashboard",
                                            others="Only the installation owner can use extension routes")
            if self.runtime.extension_registry.get(ext_id).status != "ready":
                raise DomainError("operation_unavailable", self.NOT_SET_UP)

        async def route(api, request, actor, request_id):
            await anyio.to_thread.run_sync(allowed, request, actor)
            return await handler(api, request, actor, request_id)
        return route

    def require_terminals(self):
        """A terminal-only route in managed mode (or during a switch) answers the product's normal error before anything else runs."""
        if self.terminals is not None:
            return self.terminals.require_terminals()
        from qorqut.managed_runtime import mode
        if not mode.is_terminal(getattr(self.runtime, "paths", None)):
            raise DomainError("terminal_mode_off", "Agents run as managed sessions on this installation.")
        raise DomainError("operation_unavailable", "Agent terminals are not available on this installation")

    def own_project_fields(self, operation):
        """The ``domain_fields`` of an operation that takes ``project_id`` as its own argument: the body's value reaches
        its handler and is not read as the scope option."""
        try:
            return ("project_id",) if own_project(self.runtime.registry.get(operation)) else ()
        except DomainError:
            # An operation that is not installed is refused by the application, with its own error.
            return ()

    def record_located(self, operation):
        """Whether the operation names one existing record by its id and finds that record's project itself (``RecordLookup``):
        the root route then states no scope for it, and the engine looks the record up within the caller's reach."""
        try:
            return isinstance(self.runtime.registry.get(operation).locate_scope, RecordLookup)
        except DomainError:
            return False

    def context(self, actor, slug=None):
        with self.runtime.database.read() as uow:
            project = uow.connection.execute("SELECT * FROM projects WHERE slug=? AND archived_at IS NULL", (slug,)).fetchone() if slug else None
            if slug and project is None:
                raise DomainError("not_found", "Project is not available to this principal")
            project_id = project["id"] if project else None
            if project_id:
                if not owner_may_act(uow.connection, actor.principal.id, project_id):
                    raise DomainError("not_found", "Project is not available to this principal")
            context = self.runtime.policy.context_for(actor.principal.id, project_id=project_id,
                review_project_id=project_id, uow=uow)
        return context, decode_row(project)

    def session_data(self, actor):
        with self.runtime.database.read() as uow:
            installation = uow.repository("installation").get("service")
            global_owner = bool(installation and installation["owner_principal_id"] == actor.principal.id)
        return {"principal_id": actor.principal.id, "principal_kind": "human", "display_name": actor.principal.display_name,
                "is_owner": global_owner, "is_installation_owner": global_owner,
                "operational_timezone": local_time.current_timezone(),
                "operational_timezone_source": local_time.timezone_source()}

    @staticmethod
    def _transport_operation(request):
        parts = request.path_params.get("path", "").strip("/").split("/")
        if parts[:1] == ["agent"]:
            return "agent." + parts[1] if len(parts) > 1 and parts[1] in {
                "readiness", "bootstrap", "browser", "focus", "inbox", "checkpoint", "connector-gate",
                "extension-deliveries"} else "agent"
        if parts[:2] == ["root", "operations"]:
            return "root.operation"
        if parts[:1] == ["project"]:
            return "project.operation" if "operations" in parts[2:] else "project"
        return parts[0] if parts and parts[0] in {"session", "me", "root"} else "request"

    # Generated record ids (learnings, jobs, signoffs, documents, routines,
    # ...) are uuid4s from contracts.new_id(), so `_UUID_RE` already
    # collapses those regardless of nesting depth. A Task id has no fixed
    # form (a short generated code, or a UUID or slug on older Tasks), so
    # it is templated by its position instead (`_record_position`). What
    # neither collapses is authored, non-uuid, free-form text embedded in a path: an
    # asset's real file path (compatibility.py's `["asset", *path_parts]`
    # branch, unbounded in both length and content) and a context/person
    # slug (`context/person/{slug}`, derived from a person's real name).
    # Those can start as early as the segment right after "project"/"{slug}".
    #
    # The deepest route built entirely from literal, fixed keywords (no
    # authored or generated value at all) is 4 segments long, e.g.
    # /api/project/{slug}/context/file|search|map or /api/project/{slug}/assets/upload
    # (see project_get/project_post/document_get/document_post in
    # compatibility.py). Every other real endpoint either fits within that
    # same 4-segment envelope before an id/slug appears, or extends past it
    # only through a uuid (already templated) or authored content (asset
    # paths, context/person slugs, and terminal/agent name selectors, which
    # accept either the agent's uuid or its plain registered name). Capping
    # at 4 keeps every literal-only route distinct while forcing any
    # authored tail of any length beyond it into one placeholder segment.
    _ROUTE_SEGMENT_CAP = 4

    @staticmethod
    def _record_position(parts, index):
        """Whether ``parts[index]`` holds a record id because of where it stands, whatever its form: the Task of
        /api/project/{slug}/task/{id}[/done] (see ``qorqut_operations.tasks.identity``)."""
        return index == 3 and parts[:1] == ["project"] and parts[2] == "task"

    @staticmethod
    def _route_pattern(parts):
        # Route pattern means the template ("/api/project/{slug}/notes"), not the
        # concrete slug: template the one known dynamic segment (a project
        # slug right after "project") plus any UUID-shaped segment anywhere, then
        # collapse anything past `_ROUTE_SEGMENT_CAP` into a single "…" entry
        # so an authored/free-form tail of any length is one bounded row
        # instead of a permanent counter per distinct value ever seen.
        capped = parts[:HTTPAPI._ROUTE_SEGMENT_CAP]
        templated = ["{slug}" if index == 1 and parts[:1] == ["project"] else
                     ("{id}" if _UUID_RE.fullmatch(part) or HTTPAPI._record_position(parts, index) else part)
            for index, part in enumerate(capped)]
        if len(parts) > HTTPAPI._ROUTE_SEGMENT_CAP:
            templated.append("…")
        return "/api/" + "/".join(templated)

    async def __call__(self, request):
        result = await self._dispatch(request)
        timing = REQUEST_TIMING.get()
        total_ms = (time.monotonic() - timing.started) * 1000 if timing is not None else 0.0
        db_ms = timing.db_seconds * 1000 if timing is not None else 0.0
        units = timing.units if timing is not None else 0
        # The wait/read/write split comes from the paired Operations component. An older build lacks those fields and
        # reports zeros here rather than failing the request. All of them are sums over units (see RequestTiming).
        db_wait_ms = getattr(timing, "db_wait_seconds", 0.0) * 1000 if timing is not None else 0.0
        db_read_ms = getattr(timing, "db_read_seconds", 0.0) * 1000 if timing is not None else 0.0
        db_write_ms = getattr(timing, "db_write_seconds", 0.0) * 1000 if timing is not None else 0.0
        read_units = getattr(timing, "read_units", 0) if timing is not None else 0
        write_units = getattr(timing, "write_units", 0) if timing is not None else 0
        byte_count = len(getattr(result, "body", None) or b"")
        request.scope["qorqut.total_ms"] = total_ms
        request.scope["qorqut.db_ms"] = db_ms
        request.scope["qorqut.units"] = units
        request.scope["qorqut.db_wait_ms"] = db_wait_ms
        request.scope["qorqut.db_read_ms"] = db_read_ms
        request.scope["qorqut.db_write_ms"] = db_write_ms
        request.scope["qorqut.read_units"] = read_units
        request.scope["qorqut.write_units"] = write_units
        request.scope["qorqut.response_bytes"] = byte_count
        parts = request.path_params.get("path", "").strip("/").split("/")
        self.route_counters.record(request.method, self._route_pattern(parts),
            total_ms=total_ms, db_ms=db_ms, units=units, byte_count=byte_count,
            etag=request.scope.get("qorqut.etag"))
        return result

    async def _dispatch(self, request):
        request_id = new_id()
        request.scope["qorqut.request_id"] = request_id
        request.scope["qorqut.transport_operation"] = self._transport_operation(request)
        # Each HTTP request is its own asyncio Task with an isolated context,
        # so this never needs a matching reset.
        REQUEST_TIMING.set(RequestTiming())
        try:
            self.origins.validate(request)
            parts = request.path_params.get("path", "").strip("/").split("/")
            if "token" in request.query_params:
                raise DomainError("invalid_request", "Query credentials are accepted only by the dashboard bootstrap page")
            if parts[:1] == ["agent"]:
                return await self.agent_route(request, parts)
            if parts[:1] == ["integrations"]:
                return await self.integration_route(request, parts)
            # This private, single-owner dashboard opens directly as its owner.
            # Agent bootstrap above and MCP retain their separate scoped identities.
            authorization = request.headers.get("authorization")
            credential_kind = getattr(self.authentication, "credential_kind", None)
            if (authorization and credential_kind is not None
                    and await anyio.to_thread.run_sync(lambda: credential_kind(authorization)) == "integration"):
                raise DomainError("forbidden", "Integration credentials are accepted only on the integration routes")
            actor = await anyio.to_thread.run_sync(lambda: AuthenticatedPrincipal(self.authentication.installation_owner()[0]))
            if request.method not in {"GET", "HEAD"}:
                self.origins.validate(request, mutation=True)
            if parts == ["session"] and request.method in {"GET", "POST"}:
                return response(OperationResult.ok(self.session_data(actor), request_id=request_id))
            await anyio.to_thread.run_sync(self.runtime.require_authority)
            if parts == ["root", "extensions"] and request.method == "GET":
                # The enabled UI assets of the selected extensions only: no configuration, path or secret.
                return response(OperationResult.ok(self.runtime.selection.shell_assets(), request_id=request_id))
            owner_route = self.owner_routes.get((request.method, tuple(parts)))
            if owner_route is not None:
                return await owner_route(self, request, actor, request_id)
            if parts == ["root", "attention-queue"] and request.method in {"GET", "POST"}:
                if request.headers.get("authorization") is not None:
                    raise DomainError("forbidden", "Attention queue is for the owner's dashboard")
                from qorqut.attention_queue import preferences_state, queue, queue_version
                context, _ = self.context(actor)
                body = await read_json(request, limit=131072) if request.method == "POST" else None
                async def produce():
                    data = await anyio.to_thread.run_sync(partial(queue, self.runtime, context, body, owner=actor.principal.id))
                    return response(OperationResult.ok(data, request_id=request_id))
                if request.method == "POST":
                    result = await produce()
                else:
                    # The queue reads tables no kind versions (their own write versions are in the tag: ``queue_version``), the
                    # owner's viewed and discarded files, and today's date (the discard retention window); due reminders are
                    # stored state that the reminder pass writes. Each is in the tag, read before the build, so a 304 never
                    # answers for a queue that may have changed.
                    changes = getattr(self.runtime, "changes", None)
                    extra = None if changes is None else {"sources": queue_version(self.runtime, changes),
                        "owner": context.principal_id, "today": date.today().isoformat(),
                        "preferences": await anyio.to_thread.run_sync(
                            partial(preferences_state, self.runtime.paths.runtime, context.principal_id))}
                    result = await revalidated_async(request, changes, (), None, produce, extra)
                result.headers["Cache-Control"] = "private, no-store"
                return result
            if parts == ["root", "reply-notifications"] and request.method == "GET":
                if request.headers.get("authorization") is not None:
                    raise DomainError("forbidden", "Reply notifications are for the owner's dashboard")
                from qorqut.reply_notifications import replies, replies_version
                context, _ = self.context(actor)
                after = request.query_params.get("communications_after")
                if after is not None:
                    if not after.isdigit():
                        raise DomainError("validation_error", "communications_after must be a non-negative integer")
                    after = int(after)
                async def produce():
                    data = await anyio.to_thread.run_sync(partial(replies, self.runtime, context, True, after, owner=actor.principal.id))
                    return response(OperationResult.ok(data, request_id=request_id))
                # Every source, the agent message cursor included, is a table in this database, versioned table by table
                # (``replies_version``); the cursor is in the query.
                changes = getattr(self.runtime, "changes", None)
                extra = None if changes is None else {"sources": replies_version(self.runtime, changes), "owner": context.principal_id}
                result = await revalidated_async(request, changes, (), None, produce, extra)
                result.headers["Cache-Control"] = "private, no-store"
                return result
            if parts == ["root", "onboarding"] and request.method in {"GET", "POST"}:
                if request.headers.get("authorization") is not None:
                    raise DomainError("forbidden", "Walkthrough preferences are for the owner's dashboard")
                from qorqut.onboarding_preferences import progress
                body = await read_json(request, limit=1024) if request.method == "POST" else None
                if request.method == "POST" and not isinstance(body, dict):
                    raise DomainError("validation_error", "Walkthrough preferences must be an object")
                data = await anyio.to_thread.run_sync(partial(progress, self.runtime.paths.runtime, actor.principal.id, body))
                result = response(OperationResult.ok(data, request_id=request_id))
                result.headers["Cache-Control"] = "private, no-store"
                return result
            account_routes = {("GET", ()), ("POST", ("start",)), ("POST", ("verify",)), ("POST", ("logout",))}
            if parts[:2] == ["root", "account"] and (request.method, tuple(parts[2:])) in account_routes:
                # The owner's Qorqbot sign-in (``qorqut/account.py``). The local server calls the account service, so the
                # session token never reaches the browser, an agent or ``.env``.
                if request.headers.get("authorization") is not None:
                    raise DomainError("forbidden", "The Qorqbot account is for the owner's dashboard")
                context, _ = self.context(actor)
                with self.runtime.database.read() as uow:
                    owner = uow.repository("installation").get("service")
                if context.principal_kind != "human" or not owner or owner["owner_principal_id"] != context.principal_id:
                    raise DomainError("forbidden", "Only the installation owner can manage the Qorqbot account")
                from qorqut import account
                runtime_directory = self.runtime.paths.runtime
                action = parts[2] if len(parts) > 2 else None
                if action is None:
                    call = partial(account.owner_view, runtime_directory)
                else:
                    body = await read_json(request, limit=2048)
                    if not isinstance(body, dict):
                        raise DomainError("validation_error", "An account request must be an object")
                    call = {"start": partial(account.start, runtime_directory, body),
                            "verify": partial(account.verify, runtime_directory, body),
                            "logout": partial(account.logout, runtime_directory)}[action]
                data = await anyio.to_thread.run_sync(call)
                result = response(OperationResult.ok(data, request_id=request_id))
                result.headers["Cache-Control"] = "private, no-store"
                return result
            if parts == ["root", "about"] and request.method == "GET":
                if request.headers.get("authorization") is not None:
                    raise DomainError("forbidden", "Settings details are for the owner's dashboard")
                context, _ = self.context(actor)
                with self.runtime.database.read() as uow:
                    owner = uow.repository("installation").get("service")
                if context.principal_kind != "human" or not owner or owner["owner_principal_id"] != context.principal_id:
                    raise DomainError("forbidden", "Only the installation owner can read these settings")
                from qorqut import owner_settings
                data = await anyio.to_thread.run_sync(partial(owner_settings.about_view, runtime_directory=self.runtime.paths.runtime))
                result = response(OperationResult.ok(data, request_id=request_id))
                result.headers["Cache-Control"] = "private, no-store"
                return result
            if parts == ["root", "app-update"] and request.method in {"GET", "POST"}:
                if request.headers.get("authorization") is not None:
                    raise DomainError("forbidden", "Updates are for the owner's dashboard")
                context, _ = self.context(actor)
                with self.runtime.database.read() as uow:
                    owner = uow.repository("installation").get("service")
                if context.principal_kind != "human" or not owner or owner["owner_principal_id"] != context.principal_id:
                    raise DomainError("forbidden", "Only the installation owner can update Qorqbot")
                from qorqut import app_update
                runtime_directory = self.runtime.paths.runtime
                call = partial(app_update.view, runtime_directory)
                if request.method == "POST":
                    body = await read_json(request, limit=1024)
                    checked_fields(body, {"action"}, {"action"})
                    if not isinstance(body["action"], str) or body["action"] not in {"download", "cancel", "restart", "dismiss"}:
                        raise DomainError("validation_error", "Choose a valid update action.")
                    call = partial(app_update.act, runtime_directory, body["action"])
                data = await anyio.to_thread.run_sync(call)
                result = response(OperationResult.ok(data, request_id=request_id))
                result.headers["Cache-Control"] = "private, no-store"
                return result
            if parts == ["root", "agent-trust"] and request.method in {"GET", "POST"}:
                if request.headers.get("authorization") is not None:
                    raise DomainError("forbidden", "Agent trust consent is for the owner's dashboard")
                context, _ = self.context(actor)
                with self.runtime.database.read() as uow:
                    owner = uow.repository("installation").get("service")
                if context.principal_kind != "human" or not owner or owner["owner_principal_id"] != context.principal_id:
                    raise DomainError("forbidden", "Only the installation owner can change agent trust")
                self.require_terminals()
                from qorqut.agent_trust import owner_view
                body = await read_json(request, limit=1024) if request.method == "POST" else None
                if request.method == "POST" and not isinstance(body, dict):
                    raise DomainError("validation_error", "Agent trust consent must be an object")
                agent_id = request.query_params.get("agent_id")
                data = await anyio.to_thread.run_sync(partial(owner_view, self.runtime, body, agent_id))
                result = response(OperationResult.ok(data, request_id=request_id))
                result.headers["Cache-Control"] = "private, no-store"
                return result
            if parts == ["root", "agents", "runtime"] and request.method in {"GET", "POST"}:
                # How agents run (managed sessions or terminals): the owner's own setting, never an agent's. Dispatched before the
                # per-agent routes below, which would read ``runtime`` as an agent.
                if request.headers.get("authorization") is not None:
                    raise DomainError("forbidden", "How agents run is for the owner's dashboard")
                context, _ = self.context(actor)
                with self.runtime.database.read() as uow:
                    owner = uow.repository("installation").get("service")
                if context.principal_kind != "human" or not owner or owner["owner_principal_id"] != context.principal_id:
                    raise DomainError("forbidden", "Only the installation owner can change how agents run")
                switch = getattr(self.runtime, "runtime_switch", None)
                if switch is None:
                    raise DomainError("operation_unavailable", "Switching how agents run is not available")
                if request.method == "GET":
                    data = await anyio.to_thread.run_sync(partial(switch.view, context.principal_id))
                else:
                    body = await read_json(request, limit=1024)
                    if not isinstance(body, dict):
                        raise DomainError("validation_error", "A change of how agents run must be an object")
                    checked_fields(body, {"mode", "force", "trust"}, {"mode"})
                    if body["mode"] not in ("managed", "terminal"):
                        raise DomainError("validation_error", "Choose managed or terminal")
                    for flag in ("force", "trust"):
                        if flag in body and type(body[flag]) is not bool:
                            raise DomainError("validation_error", f"{flag} must be true or false")
                    data = await anyio.to_thread.run_sync(partial(switch.start, context.principal_id, body["mode"],
                                                                  force=bool(body.get("force")), trust=bool(body.get("trust"))))
                result = response(OperationResult.ok(data, request_id=request_id))
                result.headers["Cache-Control"] = "private, no-store"
                return result
            if parts == ["root", "context-filing"] and request.method in {"GET", "POST"}:
                # Which client and model file into the shared Context (``shared_context/filing_settings.py``): the owner's own
                # setting, never an agent's.
                if request.headers.get("authorization") is not None:
                    raise DomainError("forbidden", "The Context filing setting is for the owner's dashboard")
                context, _ = self.context(actor)
                with self.runtime.database.read() as uow:
                    owner = uow.repository("installation").get("service")
                if context.principal_kind != "human" or not owner or owner["owner_principal_id"] != context.principal_id:
                    raise DomainError("forbidden", "Only the installation owner can change Context filing")
                from qorqut.shared_context import filing_settings
                if request.method == "GET":
                    data = await anyio.to_thread.run_sync(partial(filing_settings.view, self.runtime))
                else:
                    body = await read_json(request, limit=1024)
                    if not isinstance(body, dict):
                        raise DomainError("validation_error", "A Context filing change must be an object")
                    checked_fields(body, {"client", "model"})
                    data = await anyio.to_thread.run_sync(partial(filing_settings.change, self.runtime, body))
                result = response(OperationResult.ok(data, request_id=request_id))
                result.headers["Cache-Control"] = "private, no-store"
                return result
            if parts == ["root", "agent-clients"] and request.method in {"GET", "POST"}:
                if request.headers.get("authorization") is not None:
                    raise DomainError("forbidden", "Agent clients are for the owner's dashboard")
                context, _ = self.context(actor)
                with self.runtime.database.read() as uow:
                    owner = uow.repository("installation").get("service")
                if context.principal_kind != "human" or not owner or owner["owner_principal_id"] != context.principal_id:
                    raise DomainError("forbidden", "Only the installation owner can set up agent clients")
                from qorqut import owner_settings
                reader = owner_settings.agent_clients_view
                if request.method == "POST":
                    body = await read_json(request, limit=1024)
                    if not isinstance(body, dict):
                        raise DomainError("validation_error", "An agent client change must be an object")
                    checked_fields(body, {"provider", "action", "code", "method"}, {"provider", "action"})
                    if body["provider"] not in ("claude", "codex") or body["action"] not in owner_settings.ACTIONS:
                        raise DomainError("validation_error", "Choose claude or codex, and download, cancel_download, connect, switch, "
                                                              "cancel_connect or submit_code")
                    for field, limit in (("code", 512), ("method", 20)):
                        if field in body and (not isinstance(body[field], str) or len(body[field]) > limit):
                            raise DomainError("validation_error", f"{field} must be text of at most {limit} characters")
                    reader = partial(owner_settings.agent_clients_action, body["provider"], body["action"],
                                     **{field: body[field] for field in ("code", "method") if field in body})
                data = await anyio.to_thread.run_sync(reader)
                result = response(OperationResult.ok(data, request_id=request_id))
                result.headers["Cache-Control"] = "private, no-store"
                return result
            if parts == ["root", "connectors"] and request.method == "GET":
                if request.headers.get("authorization") is not None:
                    raise DomainError("forbidden", "Extensions are listed for the owner's dashboard")
                context, _ = self.context(actor)
                with self.runtime.database.read() as uow:
                    owner = uow.repository("installation").get("service")
                if context.principal_kind != "human" or not owner or owner["owner_principal_id"] != context.principal_id:
                    raise DomainError("forbidden", "Only the installation owner can see the extensions")
                from qorqut.connectors import view as connectors_view
                data = await anyio.to_thread.run_sync(partial(connectors_view, self.runtime))
                result = response(OperationResult.ok(data, request_id=request_id))
                result.headers["Cache-Control"] = "private, no-store"
                return result
            if parts[:2] == ["root", "connections"] and len(parts) in (3, 4) and (
                    (request.method == "GET" and parts[3:] in ([], ["image"])) or (request.method == "POST" and len(parts) == 3)):
                # The card of an extension that follows the contract. Nothing of a body is logged: typed set-up values go
                # to the extension's set-up handler and nowhere else.
                context = self.require_installation_owner(request, actor, headers="Extensions are set up on the owner's dashboard",
                                                          others="Only the installation owner can set up extensions")
                if self.runtime.extension_registry is None or not self.runtime.extension_registry.in_use():
                    raise DomainError("not_found", "No extension is installed.")
                from qorqut import extension_connections
                ext_id = parts[2]
                if parts[3:] == ["image"]:
                    image = await anyio.to_thread.run_sync(self.runtime.extension_setups.image, ext_id)
                    if image is None:
                        return Response(status_code=404, headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})
                    return Response(image, media_type="image/png",
                                    headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})
                if request.method == "GET":
                    data = await anyio.to_thread.run_sync(extension_connections.current, self.runtime, ext_id)
                else:
                    asked = extension_connections.parse_action(await read_json(request, limit=65536))
                    # A sign-in sends the browser back to the dashboard's own origin; no other action needs it.
                    origin = self.origins.request_origin(request) if asked["action"] in ("sign_in", "sign_in_finish") else None
                    data = await anyio.to_thread.run_sync(
                        partial(extension_connections.act, self.runtime, context, ext_id, asked, origin=origin))
                    if isinstance(data, OperationResult):
                        return response(data)
                result = response(OperationResult.ok(data, request_id=request_id))
                result.headers["Cache-Control"] = "private, no-store"
                return result
            if parts in (["root", "browser-setup"], ["root", "browser-accounts"]) and request.method in {"GET", "POST"}:
                if request.headers.get("authorization") is not None:
                    raise DomainError("forbidden", "Browser setup is for the owner's dashboard")
                context, _ = self.context(actor)
                with self.runtime.database.read() as uow:
                    owner = uow.repository("installation").get("service")
                if context.principal_kind != "human" or not owner or owner["owner_principal_id"] != context.principal_id:
                    raise DomainError("forbidden", "Only the installation owner can set up the agent browser")
                from qorqut.browser import setup as browser_setup
                if parts[1] == "browser-accounts":
                    from qorqut.browser import sign_in
                    reader = partial(sign_in.accounts, self.runtime)
                    if request.method == "POST":
                        body = await read_json(request, limit=2048)
                        checked_fields(body, {"action", "site"}, {"action", "site"})
                        if body["action"] != "sign_out":
                            raise DomainError("validation_error", "Settings can only sign out. Ask Ordubashy to connect a website.")
                        reader = partial(sign_in.sign_out, self.runtime, body["site"])
                    data = await anyio.to_thread.run_sync(reader)
                    result = response(OperationResult.ok(data, request_id=request_id))
                    result.headers["Cache-Control"] = "private, no-store"
                    return result
                reader = partial(browser_setup.view, self.runtime)
                if request.method == "POST":
                    body = await read_json(request, limit=1024)
                    if body == {"action": "retry"}:
                        reader = partial(browser_setup.ensure_all, self.runtime)
                    else:
                        raise DomainError("validation_error", "Browser setup supports retry")
                data = await anyio.to_thread.run_sync(reader)
                result = response(OperationResult.ok(data, request_id=request_id))
                result.headers["Cache-Control"] = "private, no-store"
                return result
            if parts == ["root", "agent-pins"] and request.method in {"GET", "POST"}:
                if request.headers.get("authorization") is not None:
                    raise DomainError("forbidden", "Agent pins are for the owner's dashboard")
                from qorqut.dashboard_preferences import pins
                body = await read_json(request, limit=65536) if request.method == "POST" else None
                if body is not None and not isinstance(body, dict):
                    raise DomainError("validation_error", "Pin preferences must be an object")
                data = await anyio.to_thread.run_sync(partial(pins, self.runtime.paths.runtime, actor.principal.id, body))
                result = response(OperationResult.ok(data, request_id=request_id))
                result.headers["Cache-Control"] = "private, no-store"
                return result
            if parts == ["root", "testing-mode"] and request.method in {"GET", "POST"}:
                if request.headers.get("authorization") is not None:
                    raise DomainError("forbidden", "Testing mode is for the owner's dashboard")
                from qorqut.dashboard_preferences import testing_mode
                body = await read_json(request, limit=65536) if request.method == "POST" else None
                if body is not None and not isinstance(body, dict):
                    raise DomainError("validation_error", "Testing mode must be an object")
                data = await anyio.to_thread.run_sync(partial(testing_mode, self.runtime.paths.runtime, actor.principal.id, body))
                result = response(OperationResult.ok(data, request_id=request_id))
                result.headers["Cache-Control"] = "private, no-store"
                return result
            if parts == ["root", "operational-timezone"] and request.method in {"GET", "POST"}:
                if request.headers.get("authorization") is not None:
                    raise DomainError("forbidden", "The timezone is for the owner's dashboard")
                from qorqut.dashboard_preferences import operational_timezone
                body = await read_json(request, limit=65536) if request.method == "POST" else None
                if body is not None and not isinstance(body, dict):
                    raise DomainError("validation_error", "The timezone must be an object")
                if body is not None:
                    with self.runtime.database.read() as uow:
                        installation = uow.repository("installation").get("service")
                    if not installation or installation["owner_principal_id"] != actor.principal.id:
                        raise DomainError("forbidden", "Only the installation owner sets the timezone")
                data = await anyio.to_thread.run_sync(partial(operational_timezone, self.runtime.paths.runtime, body))
                result = response(OperationResult.ok(data, request_id=request_id))
                result.headers["Cache-Control"] = "private, no-store"
                return result
            if parts == ["root", "display-preferences"] and request.method == "GET":
                # Theme, text size and desktop alerts the coordinator set for the owner (``settings_set``). Read only: a
                # browser applies them to its own stored choice; the owner's own changes stay in the browser.
                if request.headers.get("authorization") is not None:
                    raise DomainError("forbidden", "Display choices are for the owner's dashboard")
                from qorqut.dashboard_preferences import display
                data = await anyio.to_thread.run_sync(partial(display, self.runtime.paths.runtime, actor.principal.id))
                result = response(OperationResult.ok(data, request_id=request_id))
                result.headers["Cache-Control"] = "private, no-store"
                return result
            if parts == ["root", "calendar-statuses"] and request.method in {"GET", "POST"}:
                if request.headers.get("authorization") is not None:
                    raise DomainError("forbidden", "Calendar statuses are for the owner's dashboard")
                from qorqut.calendar.preferences import statuses
                context, _ = self.context(actor)
                body = await read_json(request, limit=131072) if request.method == "POST" else None
                data = await anyio.to_thread.run_sync(partial(statuses, self.runtime, context, body))
                result = response(OperationResult.ok(data, request_id=request_id))
                result.headers["Cache-Control"] = "private, no-store"
                return result
            from qorqut.overseer import http as overseer_http
            if overseer_http.matches(parts):
                if request.headers.get('authorization') is not None:
                    raise DomainError('forbidden', 'Overseer reads require the owner dashboard identity')
                context, _ = self.context(actor)
                return await overseer_http.route(self.runtime, request, context, parts, request_id)
            from qorqut.native_chat import http as native_chat_http
            if native_chat_http.matches(parts) and self.runtime.native_chat is not None:
                return await native_chat_http.route(self.runtime, request, actor.principal.id, parts, request_id)
            if parts[:1] == ["root"] and parts[1:2] in (["agents"], ["terminal"], ["terminals"], ["workspace-terminal"]):
                context, _ = self.context(actor)
                if parts == ["root", "agents"] and request.method == "GET":
                    result = await anyio.to_thread.run_sync(lambda: self.runtime.application.invoke(context, "agents_list", {}))
                    return response(result)
                if len(parts) == 4 and parts[1] == "agents" and parts[3] == "viewbox" and request.method == "GET":
                    return await self.viewbox_board(request, context, parts[2], request_id)
                if len(parts) == 5 and parts[1] == "agents" and parts[3:] == ["viewbox", "dismiss"] and request.method == "POST":
                    return await self.viewbox_dismiss(request, context, parts[2], request_id)
                if len(parts) == 4 and parts[1] == "agents" and parts[3] == "focus-layout" and request.method in {"GET", "POST"}:
                    return await self.focus_layout(request, context, parts[2], request_id)
                if len(parts) == 4 and parts[1] == "agents" and parts[3] == "browser-surfaces" and request.method == "GET" and self.compatibility:
                    data = await anyio.to_thread.run_sync(lambda: self.compatibility.local_files.browser_surfaces(context, parts[2]))
                    return JSONResponse(data, headers={"Cache-Control": "no-store"})
                if len(parts) >= 4 and parts[1] == "agents" and parts[3] == "browser-live":
                    return await self.browser_live(request, context, parts[2], parts[4:], request_id)
                if self.terminals and parts[1:2] in (["terminal"], ["terminals"], ["workspace-terminal"]):
                    # The service itself refuses in managed mode (``require_terminals``), before it touches tmux.
                    return await self.terminals.route(request, context, None, parts[1:])
                raise DomainError("not_found", "Global agent endpoint is not registered")
            if parts[:2] == ['root','release'] and len(parts)==3:
                if request.headers.get('authorization') is not None:
                    raise DomainError('forbidden','Release control requires the installation owner dashboard identity')
                from qorqut.release_worker.continuity import snapshot
                if parts[-1]=='status' and request.method=='GET':
                    data=await anyio.to_thread.run_sync(snapshot,self.runtime)
                    return response(OperationResult.ok(data,request_id=new_id()))
                if parts[-1] in {'drain','resume'} and request.method=='POST':
                    body=await read_json(request,limit=8192)
                    checked_fields(body,{'timeout'},{'timeout'})
                    if type(body['timeout']) not in (int,float) or not 0<body['timeout']<=5:
                        raise DomainError('validation_error','Drain budget must be at most five seconds')
                    admission=self.runtime.application.writer_admission
                    if admission is None:
                        raise DomainError('operation_unavailable','Application writer admission is unavailable')
                    if parts[-1]=='resume':admission.open()
                    else:
                        try:
                            await anyio.to_thread.run_sync(partial(admission.close_and_wait,timeout=body['timeout']))
                        except TimeoutError:
                            admission.open()
                            raise DomainError('busy','Application writers did not drain',retryable=True)
                    return response(OperationResult.ok({'drained':parts[-1]=='drain'},request_id=new_id()))
            if parts == ["root", "perf"] and request.method == "GET":
                # Dashboard-only observability, not a registered operation: never exposed to MCP.
                return response(OperationResult.ok({"routes": self.route_counters.snapshot()}, request_id=request_id))
            if parts[:2] == ["root", "files"]:
                return await self.files_route(request, actor, parts[2:])
            if parts[:2] == ["root", "expert-agents"]:
                return await self.expert_agents_route(request, parts[2:], request_id)
            if parts == ["root", "events"] and request.method == "GET":
                if request.headers.get("sec-fetch-site") not in (None, "same-origin"):
                    raise DomainError("csrf_required", "The change feed stream must originate in this dashboard")
                return self._events_stream(request)
            if parts == ["root", "projects", "archived"] and request.method == "GET":
                context, _ = self.context(actor)
                result = await anyio.to_thread.run_sync(
                    lambda: self.runtime.application.invoke(context, "project_archived_list", {}))
                return response(result)
            if parts == ["root", "project-restore"] and request.method == "POST":
                context, _ = self.context(actor)
                args, options = split_options(await read_json(request), domain_fields=("project_id",))
                if options.project_id is not None or options.review_project_id is not None:
                    raise DomainError("forbidden", "This endpoint requires Global scope")
                result = await anyio.to_thread.run_sync(lambda: self.runtime.domains.archive.restore(context, args, options))
                return response(result)
            if len(parts) == 3 and parts[:2] == ["root", "operations"] and parts[2] in {
                    "broadcast_recipients", "broadcasts_list", "broadcasts_get", "broadcasts_create", "broadcasts_update",
                    "broadcasts_pause", "broadcasts_resume", "broadcasts_cancel", "broadcasts_send_now",
                    "document_history_get", "files_link",
                    "management_coordinator_set", "management_list", "management_get", "management_resolve",
                    "dashboard_summary_get", "global_progress_get", "records_health", "records_reconcile",
                    "conversation_history_search", "conversation_history_get", "work_review_get",
                    # The note folders' own drift read, in the same owner-and-coordinator shape as records_health.
                    "documents_health",
                    "actions_record", "actions_list", "actions_get", "actions_correct", "actions_withdraw", "actions_config_get", "agent_context_get",
                    "costs_overview",
                    "calendar_calendars_list", "calendar_events_list", "calendar_event_get",
                    "calendar_event_create", "calendar_event_update", "calendar_event_delete", "calendar_event_respond",
                    "owner_reminder", "reminders_create", "reminders_get", "reminders_list", "reminders_update", "reminders_snooze",
                    "reminders_dismiss", "reminders_cancel",
                    "focus_get", "focus_present", "focus_edit", "focus_move", "focus_set_archived", "focus_reply", "signoffs_comment", "signoffs_notes_list", "tasks_thread_get", "crm_activity_list", "crm_activity_record",
                    "attention_get", "attention_add", "attention_remove", "todo_get", "todo_add", "todo_remove", "workers_list",
                    "workspace_types", "workspace_get",
                    "owner_conversation_get", "owner_conversation_send", "owner_conversation_mark_read", "owner_conversations_list", "owner_conversation_related", "owner_conversation_peers",
                    "timeline_view",
                    # Project record reads and explicit links: the six project_* operations and the narrow reminder read.
                    # project_id is the six operations' own argument. The root route names the Project with it and
                    # scope=global; on a project route it must be the URL's project, and the engine refuses any target
                    # differing from the selected project.
                    "project_record_get", "project_items_list", "project_items_candidates", "project_item_get",
                    "project_items_link", "project_items_unlink", "owner_reminders_list",
                    # Subprojects: the owner re-parents a Project from Global (no project route; the handler refuses one).
                    "project_move",
                    # Move to project: the source is the explicit source_project_id argument (null for Global), so the root
                    # route is allowed and the project route must agree with it. No scope selector is accepted.
                    "tasks_move_targets", "tasks_move_to_project_preview", "tasks_move_to_project",
                    "tables_move_to_project_preview", "tables_move_to_project",
                    "notes_move_to_project_preview", "notes_move_to_project",
                    # Parent-detail readers promised to the record pane: a routine's runs and a known job's own safe
                    # result. Root reads a job from Global and a routine's runs from Global or, with no scope stated, from
                    # the routine's own project; the project route reads its Project source. Both are normal
                    # reads through split_options, argument validation and policy, with no job browser or enumeration.
                    "routines_runs", "jobs_get",
                    # Global work: the eight neutral relationship operations that take the project-or-Global namespace, and the
                    # Task follow and Action discussion/follow and shared-tag operations. Each is the normal application call; Tags and
                    # Actions declare no scope input, so a caller passes none.
                    "relationship_roles_list", "relationships_list", "relationships_get", "relationships_create",
                    "relationships_update", "relationships_remove", "context_items_list", "context_items_get",
                    "tasks_follow", "actions_thread_get", "actions_follow", "actions_comment", "tags_list", "tags_create",
                    "tasks_list", "tasks_get", "tasks_notes_list", "tasks_associated_records", "tasks_records_list", "agents_activity_list", "agent_work_update", "tasks_create", "tasks_update", "tasks_assign", "tasks_comment", "tasks_complete", "tasks_config_get", "tasks_config_update", "assignees_list",
                    "project_create", "signoffs_input_create", "signoffs_input_cancel", "signoffs_source_link", "signoffs_source_unlink",
                    "context_home", "context_object", "context_expand", "context_find", "context_changes", "context_overview", "context_upload_map", "context_filings", "context_filing_costs", "context_instruct", "context_edit",
                    # Raw Global sources (scope=shared) and the exact-input and document commands of the source status UI: only these eight.
                    "context_list", "context_get", "context_search", "context_retry", "context_retract",
                    "context_queue_get", "context_queue_retry", "context_queue_discard",
                    # The record panel's Global note reader: the existing owner-only READ, which declares only ``document_id`` (the
                    # route supplies the scope). No note write and no scope input is added here.
                    "notes_get",
                    # The one note write the owner's backlog scripts run here: notes_register names its project itself
                    # through target_project_id, so the root route stays in Global scope (tools/notes_backlog/register.py).
                    "notes_register",
                    # The Learning Applier's workflows as the owner sees them: the runs (and queueing one now), the ranked
                    # clusters of observations, and the agentic layer delta proposals. Reads, and one queueing write; a
                    # proposal is approved or rejected through its Signoff, never here.
                    "experience_run_get", "experience_run_request", "experience_clusters_list", "experience_cluster_get",
                    "agentic_delta_proposals_list", "agentic_delta_proposal_get",
                    # Workflow runs as the owner sees and asks for them: the runs, the schedules, and the writes that ask for or
                    # cancel a run, work its steps (the owner is the lead) and keep a schedule. The agent's own tool
                    # (workflow_run_finish) is never here.
                    "workflow_run_request", "workflow_run_get", "workflow_runs_list", "workflow_run_cancel",
                    "workflow_step_done", "workflow_step_confirm", "workflow_step_skip", "workflow_run_supply",
                    "workflow_schedule_set", "workflow_schedule_pause", "workflow_schedule_remove", "workflow_schedules_list",
                    # The installed extensions: the owner's list, and switching one on or off for an agent.
                    "extensions_list", "extensions_switch"} and request.method == "POST":
                context, _ = self.context(actor)
                # workspace_get is the one owner cross-scope read that names its
                # target project as a domain field, not a scope selector. An
                # operation that takes project_id as its own argument keeps it too.
                domain_fields = ("project_id",) if parts[2] == "workspace_get" else self.own_project_fields(parts[2])
                args, options = split_options(await read_json(request), domain_fields=domain_fields)
                if options.project_id is not None or options.review_project_id is not None:
                    raise DomainError("forbidden", "This endpoint requires Global scope")
                # A routine's runs are located from the routine id when no scope is stated; a stated scope must be Global.
                if (parts[2] == "jobs_get" and args.get("scope") != "global") or (
                        parts[2] == "routines_runs" and args.get("scope", "global") != "global"):
                    raise DomainError("forbidden", "Global routines and jobs are read with scope=global")
                result = await anyio.to_thread.run_sync(lambda: self.runtime.application.invoke(context, parts[2], args, options))
                return response(result)
            if request.method == "POST" and (parts == ["root", "operations", "tasks_outcome_decide"] or
                    (len(parts) == 4 and parts[0] == "project" and parts[2:] == ["operations", "tasks_outcome_decide"])):
                # This records a human's own verification/waiver/reopen decision, not an agent or integration's
                # report. Do not let the generic project operation path accept a bearer for this owner UI write.
                context = self.require_installation_owner(request, actor, headers="Outcome decisions are for the owner's dashboard",
                                                          others="Only the installation owner can decide an outcome")
                scope = "global" if parts[0] == "root" else "project"
                if scope == "project":
                    context, _ = self.context(actor, parts[1])
                args, options = split_options(await read_json(request, limit=8192))
                if options.project_id is not None or options.review_project_id is not None or args.get("scope", scope) != scope:
                    raise DomainError("forbidden", "The body cannot change the Task's dashboard scope")
                args["scope"] = scope
                result = await anyio.to_thread.run_sync(
                    lambda: self.runtime.application.invoke(context, "tasks_outcome_decide", args, options))
                return response(result, statuses=self.statuses)
            if parts == ["root", "operations", "agent_terminal_start"] and request.method == "POST":
                # Chat's Start button in Terminals mode: the owner's own start of one Global agent, through the normal operation,
                # policy and durable terminal dispatch. Only a single target is accepted here; batches stay with
                # terminal_command_issue.
                context, _ = self.context(actor)
                self.require_terminals()
                args, options = split_options(await read_json(request, limit=4096))
                checked_fields(args, {"target_agent_id", "rationale"}, {"target_agent_id", "rationale"})
                if options.project_id is not None or options.review_project_id is not None:
                    raise DomainError("forbidden", "This endpoint requires Global scope")
                result = await anyio.to_thread.run_sync(lambda: self.runtime.application.invoke(context, parts[2], args, options))
                return response(result)
            if len(parts) == 3 and parts[:2] == ["root", "operations"] and parts[2] in {
                    "agents_message_send", "agents_messages_list", "agents_message_recipients"} and request.method == "POST":
                context, _ = self.context(actor)
                args, options = split_options(await read_json(request))
                if options.project_id is not None or args.get("scope", "global") != "global":
                    raise DomainError("forbidden", "Global message endpoint cannot select a project")
                args["scope"] = "global"
                result = await anyio.to_thread.run_sync(lambda: self.runtime.application.invoke(context, parts[2], args, options))
                return response(result)
            if len(parts) == 3 and parts[:2] == ["root", "operations"] and parts[2] in GLOBAL_TABLE_ROUTES and request.method == "POST":
                context, _ = self.context(actor)
                args, options = split_options(await read_json(request))
                if options.project_id is not None or args.get("scope", "global") != "global":
                    raise DomainError("forbidden", "Global tables cannot select a project")
                # A Table named by its id states no scope here: the engine finds its project (Global when it is there).
                if "scope" in args or not self.record_located(parts[2]):
                    args["scope"] = "global"
                result = await anyio.to_thread.run_sync(lambda: self.runtime.application.invoke(context, parts[2], args, options))
                return response(result)
            if parts == ["me", "agents", "activity"] and request.method == "GET":
                context, _ = self.context(actor)
                from qorqut.transport.compatibility import integer_parameter
                args = dict(request.query_params)
                checked_fields(args, {"limit", "cursor", "agent_id"}, set())
                args["limit"] = integer_parameter(args.get("limit", "100"), "limit", 1, 200)
                args["scope"] = "global"
                result = await anyio.to_thread.run_sync(lambda: self.runtime.application.invoke(context, "agents_activity_list", args))
                return response(result)
            if parts == ["me", "agents", "presence"] and request.method == "GET":
                # The navigation's working dots: each agent's state only, without the activity list's work and Task reads.
                context, _ = self.context(actor)
                data = await anyio.to_thread.run_sync(partial(self.runtime.activity.presence, context))
                return response(OperationResult.ok(data, request_id=request_id))
            if len(parts) == 6 and parts[:2] == ["me", "agents"] and parts[3:5] == ["focus", "documents"] and request.method == "GET":
                context, _ = self.context(actor)
                data = await anyio.to_thread.run_sync(partial(self.runtime.focus.owner_document, context, parts[2], parts[5]))
                return response(OperationResult.ok(data, request_id=request_id))
            if parts[:2] == ["me", "agents"] and len(parts) in {4, 5} and parts[3] == "focus":
                context, _ = self.context(actor)
                if len(parts) == 4 and request.method == "GET":
                    data = await anyio.to_thread.run_sync(partial(self.runtime.focus.owner_snapshot, context, parts[2]))
                elif len(parts) == 5 and parts[4] == "done" and request.method == "POST":
                    body = await read_json(request, limit=32768)
                    checked_fields(body, {"request_id", "note"}, {"request_id"})
                    data = await anyio.to_thread.run_sync(partial(self.runtime.focus.owner_done, context, parts[2], **body))
                else:
                    raise DomainError('not_found', 'Focus endpoint is not registered')
                return response(OperationResult.ok(data, request_id=request_id))
            if len(parts) == 6 and parts[:2] == ["me", "agents"] and parts[3:5] == ["inbox", "documents"] and request.method == "GET":
                context, _ = self.context(actor)
                data = await anyio.to_thread.run_sync(partial(self.runtime.inbox.owner_document, context, parts[2], parts[5]))
                return response(OperationResult.ok(data, request_id=request_id))
            if len(parts) == 4 and parts[:2] == ["me", "agents"] and parts[3] == "inbox" and request.method == "GET":
                context, _ = self.context(actor)
                try:
                    after = int(request.query_params.get("after", "0"))
                    if after < 0: raise ValueError
                except ValueError:
                    raise DomainError("validation_error", "Inbox cursor must be a nonnegative integer")
                data = await anyio.to_thread.run_sync(partial(self.runtime.inbox.owner_snapshot, context, parts[2], after=after))
                return response(OperationResult.ok(data, request_id=request_id))
            if parts[:2] == ["me", "attention"]:
                context, _ = self.context(actor)
                notifications = self.runtime.signoffs.notifications
                if request.method == "GET" and parts in (["me", "attention"], ["me", "attention", "deliveries"]):
                    # This aggregates across every project the owner belongs
                    # to, a set an ETag computed before any read cannot know,
                    # so ANY_SCOPE checks every known scope instead of one.
                    from qorqut.service.changes import ANY_SCOPE
                    all_items = request.query_params.get("all_items", "false").lower() == "true"
                    method = notifications.overview if parts == ["me", "attention"] else notifications.deliveries
                    async def produce():
                        data = await anyio.to_thread.run_sync(partial(method, context, all_items=all_items))
                        return response(OperationResult.ok(data, request_id=request_id))
                    return await revalidated_async(request, self.runtime.changes, {"tasks", "signoffs", "agents"}, ANY_SCOPE, produce)
                elif request.method == "POST" and len(parts) == 5 and parts[2] == "deliveries" and parts[4] == "dismiss":
                    body = await read_json(request)
                    checked_fields(body, set())
                    data = await anyio.to_thread.run_sync(partial(notifications.dismiss, context, parts[3]))
                elif request.method == "POST" and len(parts) == 5 and parts[2] == "signoffs" and parts[4] == "snooze":
                    body = await read_json(request)
                    checked_fields(body, {"until"}, {"until"})
                    data = await anyio.to_thread.run_sync(partial(notifications.snooze, context, parts[3], body["until"]))
                else:
                    raise DomainError("not_found", "Attention endpoint is not registered")
                return response(OperationResult.ok(data, request_id=request_id))
            if parts[:2] == ["me", "management"] and request.method == "GET":
                context, _ = self.context(actor)
                if len(parts) == 2:
                    args = {"scope": "global", "all_items": True}
                    result = await anyio.to_thread.run_sync(lambda: self.runtime.application.invoke(context, "management_list", args))
                elif len(parts) == 3:
                    args = {"scope": "global", "routing_id": parts[2]}
                    result = await anyio.to_thread.run_sync(lambda: self.runtime.application.invoke(context, "management_get", args))
                else:
                    raise DomainError("not_found", "Management endpoint is not registered")
                return response(result)
            if parts[:2] == ["root", "signoffs"]:
                context, _ = self.context(actor)
                return await self.signoff_route(request, context, parts[1:])
            if parts[:1] == ["project"] and len(parts) >= 2:
                context, project = await anyio.to_thread.run_sync(lambda: self.context(actor, parts[1]))
                tail = parts[2:]
                if len(tail) == 3 and tail[0] == "data-uploads" and tail[2] == "download" and request.method == "GET":
                    return await self.data_upload_download(context, tail[1])
                if tail[:1] == ["signoffs"]:
                    return await self.signoff_route(request, context, tail)
                if len(tail) == 3 and tail[0] == "agents" and tail[2] == "permissions" and request.method == "POST":
                    body = await read_json(request)
                    checked_fields(body, {"expected_revision", "idempotency_key", "overrides"}, {"expected_revision", "idempotency_key", "overrides"})
                    options = InvocationOptions(expected_revision=body["expected_revision"], idempotency_key=body["idempotency_key"])
                    result = await anyio.to_thread.run_sync(lambda: self.runtime.application.invoke(context, "permissions_set", {"agent_id": tail[1], "overrides": body["overrides"]}, options))
                    return response(result)
                if len(tail) == 2 and tail[0] == "operations" and request.method == "POST":
                    body = await read_json(request, limit=28 * 1024 * 1024 if tail[1] == "data_uploads_upload" else 2 * 1024 * 1024)
                    args, options = split_options(body, domain_fields=self.own_project_fields(tail[1]))
                    for guard in self.guards:
                        if guard.names(tail[1]):
                            options = guard.check(request, tail[1], args, options)
                    if options.project_id is not None and options.project_id != context.project_id:
                        raise DomainError("forbidden", "The body cannot change the URL's selected project")
                    if tail[1] in {"routines_runs", "jobs_get"} and args.get("scope") == "global":
                        raise DomainError("forbidden", "Global routines and jobs are read from the root route")
                    result = await anyio.to_thread.run_sync(lambda: self.runtime.application.invoke(context, tail[1], args, options))
                    return response(result, statuses=self.statuses)
                if tail[:1] == ["chat"]:
                    raise DomainError("legacy_chat_retired", "Project chat execution is retired; use Chat")
                if self.compatibility:
                    return await self.compatibility.project_route(request, context, project, tail)
            elif self.compatibility:
                context, _ = self.context(actor)
                return await self.compatibility.global_route(request, context, parts)
            raise DomainError("not_found", "Endpoint is not registered")
        except DomainError as exc:
            return failure(exc, request_id, statuses=self.statuses)
        except Exception:
            logger.exception("HTTP request failed: %s", request_id)
            return failure(DomainError("internal_error", "The request failed; use its correlation ID for diagnosis"), request_id)

    def _file_scope(self, actor):
        """The owner's own invocation context per scope: ``project_id`` (None for Global) to the context it reads in."""
        def scope(project_id):
            if project_id is None:
                return self.context(actor)[0]
            with self.runtime.database.read() as uow:
                row = uow.connection.execute("SELECT slug FROM projects WHERE id=? AND archived_at IS NULL", (project_id,)).fetchone()
            if row is None:
                raise DomainError("not_found", "Project is not available to this principal")
            return self.context(actor, row["slug"])[0]
        return scope

    async def expert_agents_route(self, request, tail, request_id):
        """The expert sessions' owner routes (``qorqut/expert_agents/http.py``), handed the path after the prefix.

        Reached only after the Host/Origin checks, by the private tokenless owner dashboard: the same boundary as the
        file routes. Any explicit ``Authorization`` header, human, agent, integration or invalid, is refused here
        before the session store or the disk is touched (the surface repeats the check). Never a registered operation,
        so it is not exposed to MCP. An installation that did not compose the expert agents answers ``not_found``."""
        if request.headers.get("authorization") is not None:
            raise DomainError("forbidden", "Expert agents are for the owner's dashboard")
        surface = getattr(self.runtime, "expert_agents", None)
        if surface is None:
            raise DomainError("not_found", "Expert agents are not available on this installation")
        return await surface.route(request, tail, request_id)

    async def files_route(self, request, actor, tail):
        """The owner's file viewer reads directories, metadata, previews, downloads and saved history, and saves one edit.

        Reached only after the Host/Origin checks, by the private tokenless owner dashboard, which acts as the
        installation owner. ``credential_kind`` only classifies a stored token (a revoked or another person's human
        credential included), so it cannot authorize here: any explicit ``Authorization`` header, human, agent,
        integration or invalid, is refused before the database or disk is touched. Never a registered operation, so
        it is not exposed to MCP; GET only reads, records no history and creates no document ID, and the one POST
        saves the text of a file in a project's own content folder. Every answer is
        ``Cache-Control: private, no-store``; a download is always an attachment of octet-stream bytes streamed from
        the opened file, never served as same-origin HTML.
        """
        if request.headers.get("authorization") is not None:
            raise DomainError("forbidden", "The file viewer is for the owner's dashboard and takes no bearer credential")
        if request.method == "POST":
            return await self.files_save(request, actor, tail)
        if request.method != "GET" or len(tail) != 1 or tail[0] not in {"directory", "metadata", "content", "download", "history", "image", "pdf", "video", "page"}:
            raise DomainError("not_found", "File endpoint is not registered")
        from qorqut.file_viewer import service as file_service
        from qorqut.file_viewer.paths import reject_bad_escapes
        reject_bad_escapes(request.scope.get("query_string", b""))
        items, action = request.query_params.multi_items(), tail[0]

        def read():
            viewer = file_service.FileViewer(self.runtime, self._file_scope(actor))
            if action == "directory":
                from qorqut.file_viewer.explorer import directory
                return directory(viewer, items)
            if action == "history":
                return viewer.history(*file_service.parse_history_query(items, viewer.roots))
            return getattr(viewer, action)(viewer.selector(items))

        data = await anyio.to_thread.run_sync(read)
        if action not in {"download", "image", "pdf", "video", "page"}:
            result = response(OperationResult.ok(data, request_id=request.scope["qorqut.request_id"]))
            result.headers["Cache-Control"] = "private, no-store"
            return result
        name, size, body = data
        headers = {"Cache-Control": "private, no-store", "Content-Length": str(size),
                   "Content-Disposition": file_service.content_disposition(name)}
        media_type = "application/octet-stream"
        if action == "video":
            media_type = name  # Validated video MIME from the already opened descriptor.
            headers["Content-Disposition"] = "inline"
            headers["Content-Security-Policy"] = "default-src 'none'; sandbox"
            headers["Accept-Ranges"] = "bytes"
            if not isinstance(body, bytes):
                span = _byte_range(request.headers.get("range"), size)
                if span == "unsatisfiable":
                    body.close()
                    headers["Content-Range"] = f"bytes */{size}"
                    headers["Content-Length"] = "0"
                    return Response(status_code=416, headers=headers)
                if span is not None:
                    start, end = span
                    headers["Content-Range"] = f"bytes {start}-{end}/{size}"
                    headers["Content-Length"] = str(end - start + 1)
                    return StreamingResponse(body.chunks_range(start, end - start + 1), status_code=206, media_type=media_type,
                                             headers=headers, background=BackgroundTask(body.close))
        elif action == "image":
            media_type = name  # Validated raster MIME from the already opened descriptor.
            headers["Content-Disposition"] = "inline"
            headers["Content-Security-Policy"] = "default-src 'none'; sandbox"
        elif action == "page":
            # An HTML file run as a page inside the viewer's frame: scripts, forms, popups and the network work, but the sandbox
            # gives it a unique origin, so it cannot read the dashboard, its session or the owner API.
            media_type = "text/html; charset=utf-8"
            headers["Content-Disposition"] = "inline"
            headers["Content-Security-Policy"] = "sandbox allow-scripts allow-forms allow-popups allow-modals"
        elif action == "pdf":
            # Shown by the browser's own PDF viewer, which a sandboxed document cannot host; the policy still allows
            # nothing else to load from it.
            media_type = "application/pdf"
            headers["Content-Disposition"] = file_service.content_disposition(name).replace("attachment", "inline", 1)
            headers["Content-Security-Policy"] = "default-src 'none'"
        if isinstance(body, bytes):
            return Response(body, media_type=media_type, headers=headers)
        return StreamingResponse(body.chunks(), media_type=media_type, headers=headers,
                                 background=BackgroundTask(body.close))

    async def files_save(self, request, actor, tail):
        """Save the owner's edit of one file in a project's own content folder (``POST /api/root/files/save``).

        The owner-only boundary of the reads applies unchanged (any ``Authorization`` header is refused before this
        method is entered, and the Host/Origin checks run before dispatch), and it carries what the other owner route
        that changes something carries (the Focus layout save): a ``application/json`` body of bounded size, checked
        fields, and a ``private, no-store`` answer. The body names exactly one of ``text`` (the whole source, as the
        textarea holds it) or ``edits`` (the text-run changes of an HTML page). Which files may be edited, whether the
        text fits, whether an edit names a run of the file and whether the file changed since the page read it are
        decided by ``FileViewer.save`` through the viewer's own resolver.
        """
        if tail != ["save"]:
            raise DomainError("not_found", "File endpoint is not registered")
        from qorqut.file_viewer import service as file_service
        body = await read_json(request, limit=file_service.SAVE_REQUEST_BYTES)
        checked_fields(body, {"path", "text", "expected_sha256", "edits"}, {"path", "expected_sha256"})

        def save():
            viewer = file_service.FileViewer(self.runtime, self._file_scope(actor))
            return viewer.save(viewer.selector([("path", body["path"])]), body.get("text"), body["expected_sha256"],
                               edits=body.get("edits"))

        data = await anyio.to_thread.run_sync(save)
        result = response(OperationResult.ok(data, request_id=request.scope["qorqut.request_id"]))
        result.headers["Cache-Control"] = "private, no-store"
        return result

    def _events_stream(self, request):
        """SSE change feed for the owner dashboard: qorqut/service/changes.py.

        Never a registered operation (no `application.invoke`, so it cannot
        appear in `tools/list`/`tools/call`), matching `root/perf` above.
        Subscribing is a fast, lock-protected, in-memory call, so this method
        itself does not need to be a coroutine; only the generator Starlette
        drains is async.
        """
        from qorqut.service.changes import HEARTBEAT_SECONDS
        changes = self.runtime.changes
        if changes is None:
            raise DomainError("not_found", "The change feed is not registered")
        subscriber = changes.subscribe()

        def frame(event):
            return f"id: {event['seq']}\ndata: {json.dumps(event)}\n\n".encode()

        async def events():
            # A dedicated limiter, not the shared worker pool: this blocks a
            # thread for up to a second at a time for the stream's whole life,
            # same reasoning as any long-lived stream.
            idle_limiter = anyio.CapacityLimiter(1)
            last_seq = 0
            last_heartbeat = time.monotonic()
            try:
                header = request.headers.get("last-event-id")
                requested = None
                if header is not None:
                    try:
                        requested = int(header)
                    except ValueError:
                        requested = None
                # No header at all means a freshly-loaded tab: it just read
                # everything fresh over the normal API, so there is nothing to
                # replay and no need to tell it to reset.
                if header is not None:
                    replay = changes.replay_since(requested) if requested is not None else None
                    if replay is None:
                        yield b"event: reset\ndata: {}\n\n"
                    else:
                        for event in replay:
                            yield frame(event)
                            last_seq = event["seq"]
                while not STOPPING.is_set() and not await request.is_disconnected():
                    try:
                        event = await anyio.to_thread.run_sync(subscriber.queue.get, True, 1.0, limiter=idle_limiter)
                    except queue.Empty:
                        event = None
                    if subscriber.dropped:
                        # The queue overflowed while this subscriber was slow;
                        # its own missed events are unrecoverable, so tell the
                        # client to refetch rather than resume from a gap.
                        subscriber.dropped = False
                        yield b"event: reset\ndata: {}\n\n"
                    if event is None:
                        if time.monotonic() - last_heartbeat >= HEARTBEAT_SECONDS:
                            yield b": heartbeat\n\n"
                            last_heartbeat = time.monotonic()
                        continue
                    if event["seq"] <= last_seq:
                        continue  # Already sent via the replay above.
                    last_seq = event["seq"]
                    yield frame(event)
                    last_heartbeat = time.monotonic()
            finally:
                changes.unsubscribe(subscriber)

        return StreamingResponse(events(), media_type="text/event-stream", headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})

    async def browser_live(self, request, context, agent_id, tail, request_id):
        """The installation owner's live view of an agent's browser (``qorqut.browser.live``): its tabs, one tab as a stream
        of pictures, the owner's pointer and keys sent back, and the dashboard's word on which picture has reached it.
        Dashboard only; never a registered operation."""
        from qorqut.browser import live
        if request.headers.get("authorization") is not None:
            raise DomainError("forbidden", "The live browser view is for the owner's dashboard")
        with self.runtime.database.read() as uow:
            owner = uow.repository("installation").get("service")
        if context.principal_kind != "human" or not owner or owner["owner_principal_id"] != context.principal_id:
            raise DomainError("forbidden", "Only the installation owner can watch an agent's browser")
        if request.headers.get("sec-fetch-site") not in (None, "same-origin"):      # as the change feed: only this dashboard
            raise DomainError("csrf_required", "The live browser view must originate in this dashboard")
        edge, binding = None, None
        if tail[:1] == ["edge"]:
            from qorqut.browser import setup
            edge = self.runtime.browser_access.edge
            if request.method == "POST" and request.headers.get("sec-fetch-site") != "same-origin":
                raise DomainError("csrf_required", "Use the dashboard to share your Edge tab.")
            if tail == ["edge"] or tail == ["edge", "tabs"]:
                if tail == ["edge"] and request.method == "GET":
                    data = {"supported": edge.supported, "preferred": edge.preferred(agent_id), "browser_wide": agent_id == edge.browser_agent,
                            "selection": await anyio.to_thread.run_sync(edge.state, agent_id)}
                elif not edge.supported:
                    raise DomainError("operation_unavailable", "Use my Edge requires a Qorqbot service running in WSL.")
                elif tail == ["edge", "tabs"] and request.method == "GET":
                    data = {"tabs": await anyio.to_thread.run_sync(edge.call, "tabs")}
                elif tail == ["edge"] and request.method == "POST":
                    body = await read_json(request, limit=4096)
                    checked_fields(body, {"action", "expected", "tab"}, {"action", "expected"})
                    if body["action"] in ("select", "connect"):
                        _, agents = await anyio.to_thread.run_sync(setup.targets, self.runtime)
                        if not any(item["agent_id"] == agent_id for item in agents):
                            raise DomainError("not_found", "Select a registered Global agent.")
                    state = await anyio.to_thread.run_sync(edge.update, agent_id, body["action"], body["expected"], body.get("tab"))
                    data = {"selection": state}
                else:
                    raise DomainError("not_found", "Unknown Edge control.")
                result = response(OperationResult.ok(data, request_id=request_id))
                result.headers["Cache-Control"] = "private, no-store"
                return result
            if len(tail) < 2:
                raise DomainError("not_found", "Edge session is missing.")
            binding, tail = tail[1], tail[2:]
        if not tail and request.method == "GET":
            def listing():
                tabs = edge.listed(agent_id, binding) if edge else live.tabs(live.port(self.runtime, agent_id))
                return {"agent_id": agent_id, "tabs": tabs}
            result = response(OperationResult.ok(await anyio.to_thread.run_sync(listing), request_id=request_id))
            result.headers["Cache-Control"] = "private, no-store"
            return result
        def active_view(identity):
            view = live.view(agent_id, identity)
            if getattr(view, "edge_binding", None) != binding:
                raise DomainError("not_found", "This view belongs to a different browser selection.")
            return view

        if tail == ["input"] and request.method == "POST":
            body = await read_json(request, limit=262144)
            checked_fields(body, {"view", "events", "order"}, {"view", "events"})
            await anyio.to_thread.run_sync(active_view(body["view"]).send, body["events"], body.get("order"))
            return response(OperationResult.ok({}, request_id=request_id))
        if tail == ["received"] and request.method == "POST":
            body = await read_json(request, limit=4096)
            checked_fields(body, {"view", "picture", "width"}, {"view", "picture"})
            view = active_view(body["view"])
            if body.get("width") is None:
                view.confirm(body["picture"])       # only notes a number: no thread to wait for, many times a second
            else:
                await anyio.to_thread.run_sync(view.confirm, body["picture"], body["width"])
            return response(OperationResult.ok({}, request_id=request_id))
        if tail != ["stream"] or request.method != "GET":
            raise DomainError("not_found", "Live browser endpoint is not registered")
        tab, width = request.query_params.get("tab"), request.query_params.get("width")

        def event(name, data):
            return f"event: {name}\ndata: {json.dumps(data, separators=(',', ':'))}\n\n".encode()

        async def events():
            # Its own limiter: this holds one thread for the stream's whole life (see the change feed above).
            limiter = anyio.CapacityLimiter(1)
            listed, checked_at, sent_at = None, 0.0, time.monotonic()
            # Opened here, not before the response: a generator that never starts never runs its ``finally``, so a request
            # cancelled between the two leaked the view. Shielded, so the view that was opened is always the one closed below.
            view, refusal = None, None
            with anyio.CancelScope(shield=True):
                try:
                    if edge:
                        view = await anyio.to_thread.run_sync(edge.open_view, agent_id, binding, tab, width)
                    else:
                        view, port = await anyio.to_thread.run_sync(live.open_view, self.runtime, agent_id, tab, width)
                except DomainError as error:
                    refusal = error
            if refusal is not None:
                yield event("refused", {"code": refusal.code, "message": refusal.message})
                return
            try:
                yield event("open", {"view": view.id, "tab": tab})
                while not STOPPING.is_set() and not await request.is_disconnected():
                    if time.monotonic() - checked_at >= 2:
                        current = (await anyio.to_thread.run_sync(edge.listed, agent_id, binding) if edge
                                   else await anyio.to_thread.run_sync(live.tabs, port))
                        checked_at = time.monotonic()
                        if current != listed:
                            listed = current
                            yield event("tabs", current)
                        if tab not in [item["id"] for item in current]:
                            break
                    picture = await anyio.to_thread.run_sync(view.next, 0.5, limiter=limiter)
                    if picture is not None:
                        yield event("frame", picture)
                        sent_at = time.monotonic()
                    elif time.monotonic() - sent_at >= 15:
                        yield b": heartbeat\n\n"
                        sent_at = time.monotonic()
                yield event("closed", {})
            except (live.Closed, DomainError):
                yield event("closed", {})
            finally:
                # When the dashboard leaves, the server cancels this stream, and a cancelled scope refuses every further
                # wait: unshielded, the view (its DevTools connection and Chrome's screencast) stayed open for good.
                with anyio.CancelScope(shield=True):
                    await anyio.to_thread.run_sync(view.close)

        return StreamingResponse(events(), media_type="text/event-stream", headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})

    async def data_upload_download(self, context, identity):
        from urllib.parse import quote
        def read():
            with self.runtime.database.read() as uow:
                self.runtime.application.authorize(context, self.runtime.registry.get("data_uploads_get"), (), uow)
                return self.runtime.domains.data_uploads.download(context, identity, uow)
        name, data = await anyio.to_thread.run_sync(read)
        return Response(data, media_type="application/octet-stream", headers={"Cache-Control": "no-store",
            "Content-Disposition": "attachment; filename*=UTF-8''" + quote(name, safe="")})

    def shows_live_tab(self, context, signoff_id):
        """Whether the Signoff's detail holds the browser's live tab, which no tag can vouch for; also true for an id this caller
        cannot read, so that the ordinary read answers it (and refuses it) with no tag, as it always did."""
        try:
            with self.runtime.database.read() as uow:
                return self.runtime.signoffs.notifications.shows_live_tab(context, signoff_id, uow)
        except DomainError:
            return True

    async def signoff_route(self, request, context, tail):
        if request.method == "GET":
            if len(tail) == 1:
                args = dict(request.query_params)
                if "limit" in args:
                    try:
                        args["limit"] = int(args["limit"])
                    except ValueError:
                        raise DomainError("validation_error", "Signoff limit must be an integer") from None
                if args.get("updated_after") == "0":
                    args["updated_after"] = 0
                if "responded" in args:
                    if args["responded"] not in {"true", "false"}:
                        raise DomainError("validation_error", "responded must be true or false")
                    args["responded"] = args["responded"] == "true"
                if "states" in args:
                    args["states"] = args["states"].split(",")
                if "execution_states" in args:
                    args["execution_states"] = args["execution_states"].split(",")
                if "scope" in args and args["scope"] != ("project" if context.project_id else "global"):
                    raise DomainError("forbidden", "Queue scope differs from the URL")
                args["scope"] = "project" if context.project_id else "global"
                async def produce():
                    result = await anyio.to_thread.run_sync(lambda: self.runtime.application.invoke(context, "signoffs_list", args))
                    return response(result)
                return await revalidated_async(request, self.runtime.changes, {"signoffs"}, context.project_id, produce)
            if len(tail) == 2:
                arguments = {}
                if 'draft_history_before' in request.query_params:
                    raw = request.query_params['draft_history_before']
                    if not re.fullmatch(r'[1-9][0-9]{0,17}', raw):
                        raise DomainError('validation_error', 'draft_history_before must be a positive integer')
                    arguments['draft_history_before'] = int(raw)
                async def produce():
                    return response(await anyio.to_thread.run_sync(lambda: self.runtime.signoffs.get(context, tail[1], **arguments)))
                changes = getattr(self.runtime, "changes", None)
                if changes is None or await anyio.to_thread.run_sync(partial(self.shows_live_tab, context, tail[1])):
                    return await produce()
                # Tagged by the Signoff kinds that move and by the tables the detail reads, which are in the tag's extra: the
                # versions are read before the build, so a 304 never answers for a Signoff that may have changed.
                from qorqut.attention_queue import detail_version
                return await revalidated_async(request, changes, {"signoffs", "tasks", "agents"}, context.project_id, produce,
                                               {"sources": detail_version(self.runtime, changes), "owner": context.principal_id})
        if request.method == "POST" and len(tail) == 3 and tail[2] == "draft":
            body = await read_json(request, limit=256 * 1024)
            required = {"values", "proposal_revision", "payload_hash", "expected_status_revision", "idempotency_key"}
            checked_fields(body, required, required)
            return response(await anyio.to_thread.run_sync(partial(self.runtime.signoffs.save_draft, context, tail[1], **body)))
        if request.method == "POST" and len(tail) == 3 and tail[2] == "amend":
            body = await read_json(request)
            required = {"changes", "proposal_revision", "payload_hash", "expected_status_revision", "idempotency_key"}
            checked_fields(body, required, required)
            return response(await anyio.to_thread.run_sync(partial(self.runtime.signoffs.amend, context, tail[1], **body)))
        if request.method == "POST" and len(tail) == 3 and tail[2] == "respond":
            body = await read_json(request)
            required = {"proposal_revision", "payload_hash", "expected_status_revision", "idempotency_key"}
            checked_fields(body, required | {"notes", "selected_choices", "draft_values", "answers", "talk_first"}, required)
            return response(await anyio.to_thread.run_sync(partial(self.runtime.signoffs.respond, context, tail[1], **body)))
        if request.method == "POST" and len(tail) == 3 and tail[2] in {"approve", "reject", "retry"}:
            body = await read_json(request)
            required = {"proposal_revision", "payload_hash", "expected_status_revision", "idempotency_key"}
            checked_fields(body, required | {"feedback"}, required)
            method = self.runtime.signoffs.retry if tail[2] == "retry" else self.runtime.signoffs.review
            if tail[2] == "retry":
                checked_fields(body, required, required)
                call = partial(method, context, tail[1], **body)
            else:
                call = partial(method, context, tail[1], decision=tail[2], **body)
            return response(await anyio.to_thread.run_sync(call))
        raise DomainError("not_found", "Signoff endpoint is not registered")

    async def integration_route(self, request, parts):
        """The narrow cross-application surface; bearer integration identity only. The generic credential dispatch is
        core's; the identity lookup and every route belong to the selected extension that registered the slug."""
        if not self.integration_routes:
            raise DomainError("not_found", "Endpoint is not registered")
        await anyio.to_thread.run_sync(self.runtime.require_authority)
        actor = await anyio.to_thread.run_sync(lambda: self.authentication.integration(request.headers.get("authorization")))
        request.scope["qorqut.auth"] = actor
        if len(parts) < 2 or parts[1] != actor.integration_slug:
            raise DomainError("forbidden", "The integration credential does not own this route")
        route = self.integration_routes.get((parts[1], request.method, tuple(parts[2:])))
        if route is None:
            raise DomainError("not_found", "Integration endpoint is not registered")
        return await route(self, request, actor, request.scope.get("qorqut.request_id", new_id()))

    async def viewbox_board(self, request, context, agent_id, request_id):
        """Owner-only bounded read of one agent's Viewbox board; conditional so a visible pane can refresh cheaply.

        The private tokenless dashboard is the installation owner, so a bearer credential can never authorize this read:
        any explicit ``Authorization`` header (agent, human, owner session, invalid or empty) is refused before the board is read.
        """
        if request.headers.get("authorization") is not None:
            raise DomainError("forbidden", "The Viewbox board is for the owner's dashboard and takes no bearer credential")
        from qorqut.viewbox_preferences import board_with_dismissals, revision
        data = await anyio.to_thread.run_sync(partial(
            board_with_dismissals, self.runtime.domains.viewbox, self.runtime.paths.runtime, context, agent_id))
        # The owner's dismissals are part of what the pane shows, so they are part of the tag.
        etag = f'W/"viewbox-{data["agent_id"]}-{data["revision"]}-{revision(data["dismissed_attention_ids"])}"'
        candidates = {value.strip() for value in request.headers.get("if-none-match", "").split(",")}
        if etag in candidates:
            return Response(status_code=304, headers={"ETag": etag, "Cache-Control": "private, no-store"})
        result = response(OperationResult.ok(data, request_id=request_id))
        result.headers["ETag"] = etag
        result.headers["Cache-Control"] = "private, no-store"
        return result

    async def viewbox_dismiss(self, request, context, agent_id, request_id):
        """Owner-only, idempotent: remember that one exact current placement is dismissed from the Focus queue.

        Same bearer refusal as the board read. The board, its source and the viewed acknowledgements are untouched.
        """
        if request.headers.get("authorization") is not None:
            raise DomainError("forbidden", "The Viewbox board is for the owner's dashboard and takes no bearer credential")
        from qorqut.viewbox_preferences import dismiss
        body = await read_json(request, limit=4096)
        data = await anyio.to_thread.run_sync(partial(
            dismiss, self.runtime.domains.viewbox, self.runtime.paths.runtime, context, agent_id, body))
        result = response(OperationResult.ok(data, request_id=request_id))
        result.headers["Cache-Control"] = "private, no-store"
        return result

    async def focus_layout(self, request, context, agent_id, request_id):
        """Owner-only read or revision-checked save of one agent's personal Focus text blocks, plus the matching Focus card IDs.

        No bearer credential of any kind can authorize it, and reading creates nothing. The layout is a dashboard preference
        outside every Focus card, task and agent context; the card IDs are read-only and never accepted from a save.
        """
        if request.headers.get("authorization") is not None:
            raise DomainError("forbidden", "Focus layouts are for the owner's dashboard and take no bearer credential")
        from qorqut.focus_layout_preferences import MAX_REQUEST_BYTES, layout, query_flags
        flags = query_flags(request.query_params.multi_items())
        body = None
        if request.method == "POST":
            try:
                body = await read_json(request, limit=MAX_REQUEST_BYTES)
            except DomainError as error:
                if error.code != "payload_too_large":
                    raise
                raise DomainError("validation_error", "A Focus layout request is limited to 1 MiB",
                                  field_errors={"blocks": "the encoded request exceeds 1 MiB"}) from None
        data = await anyio.to_thread.run_sync(partial(layout, self.runtime, context, agent_id, body, **flags))
        result = response(OperationResult.ok(data, request_id=request_id))
        result.headers["Cache-Control"] = "private, no-store"
        return result

    async def agent_route(self, request, parts):
        agent_route = self.agent_routes.get((request.method, tuple(parts))) or self.agent_routes.get((None, tuple(parts)))
        if agent_route is not None:
            await anyio.to_thread.run_sync(self.runtime.require_authority)
            return await agent_route(self, request)
        if request.method == "POST" and parts == ["agent", "focus", "browser"]:
            await anyio.to_thread.run_sync(self.runtime.require_authority)
            actor = await anyio.to_thread.run_sync(lambda: self.authentication.agent(request.headers.get("authorization")))
            request.scope["qorqut.auth"] = actor
            body = await read_json(request, limit=8192)
            fields = {"registration_id", "consumer_id", "command", "command_id", "phase",
                      "turn_id", "lease_id"}
            checked_fields(body, fields, {"registration_id", "consumer_id", "command", "command_id", "phase"})
            if body.pop("registration_id") != actor.registration_id:
                raise DomainError('forbidden', 'Browser registration is not bound to this credential')
            # Recheck current authority without rebuilding the agent's authored startup bundle
            # for each browser command. The Focus service checks the prepared session claim.
            context, _ = await anyio.to_thread.run_sync(partial(self.context, actor))
            turn = None
            if body["phase"] == "running" and self.runtime.browser_access is not None:
                acquired = await anyio.to_thread.run_sync(partial(self.runtime.browser_access.configured_control,
                    actor.principal, "acquire", consumer_id=body["consumer_id"]))
                body.update({"turn_id": acquired["turn"]["id"], "lease_id": acquired["turn"]["lease_id"]})
                turn = acquired
            elif body["phase"] == "active" and self.runtime.browser_access is not None:
                await anyio.to_thread.run_sync(partial(self.runtime.browser_access.configured_control,
                    actor.principal, "renew", consumer_id=body["consumer_id"],
                    turn_id=body.get("turn_id"), lease_id=body.get("lease_id")))
            try:
                data = await anyio.to_thread.run_sync(partial(self.runtime.focus.browser_activity, context,
                                                               **{key: body[key] for key in ("consumer_id", "command", "command_id", "phase")}))
            except Exception:
                if turn is not None:
                    await anyio.to_thread.run_sync(partial(self.runtime.browser_access.configured_control,
                        actor.principal, "release", consumer_id=body["consumer_id"],
                        turn_id=turn["turn"]["id"], lease_id=turn["turn"]["lease_id"]))
                raise
            if body["phase"] in {"finished", "failed"} and self.runtime.browser_access is not None:
                await anyio.to_thread.run_sync(partial(self.runtime.browser_access.configured_control,
                    actor.principal, "release", consumer_id=body["consumer_id"],
                    turn_id=body.get("turn_id"), lease_id=body.get("lease_id")))
            if turn:
                data = {**data, "browser_turn": turn}
            return response(OperationResult.ok(data, request_id=new_id()))
        if request.method == "POST" and parts == ["agent", "readiness"]:
            # Readiness validates the prepared registration without creating a
            # session, inbox lease, delivery receipt, or other mutation.
            await anyio.to_thread.run_sync(self.runtime.require_authority)
            actor = await anyio.to_thread.run_sync(lambda: self.authentication.agent(request.headers.get("authorization")))
            request.scope["qorqut.auth"] = actor
            body = await read_json(request, limit=8192)
            checked_fields(body, {"registration_id"}, {"registration_id"})
            if body["registration_id"] != actor.registration_id:
                raise DomainError("forbidden", "Readiness registration is not bound to this credential")
            config = await anyio.to_thread.run_sync(lambda: self.runtime.resolver.resolve_agent_config(
                actor.principal, session_registration={"registration_id": body["registration_id"]}))
            preparation = config.data.get("preparation", {})
            return response(OperationResult.ok({
                "ready": preparation.get("ready") is True,
                "effective_config_id": config.effective_config_id,
            }, request_id=new_id()))
        if request.method == "POST" and parts == ["agent", "delegation", "browser"]:
            await anyio.to_thread.run_sync(self.runtime.require_authority)
            actor = await anyio.to_thread.run_sync(lambda: self.authentication.agent(request.headers.get("authorization")))
            request.scope["qorqut.auth"] = actor
            if actor.delegation_assignment_id is None:
                raise DomainError("forbidden", "Only a bound durable worker may use assignment browser access")
            body = await read_json(request, limit=128 * 1024)
            checked_fields(body, {"action", "turn_id", "lease_id", "turn_token", "command",
                                  "checkpoint", "last_action", "pending_outcome", "next_action", "lease_seconds", "reason"},
                           {"action"})
            access = self.runtime.browser_access
            if access is None:
                raise DomainError("operation_unavailable", "Browser access is not installed", retryable=True)
            data = await anyio.to_thread.run_sync(access.worker, actor, body["action"], body)
            result = response(OperationResult.ok(data, request_id=request.scope.get("qorqut.request_id", new_id())))
            result.headers["Cache-Control"] = "no-store"
            return result
        if request.method == "POST" and parts in (["agent", "delegation", "claim"],
                ["agent", "delegation", "poll"], ["agent", "delegation", "fail"]):
            await anyio.to_thread.run_sync(self.runtime.require_authority)
            actor = await anyio.to_thread.run_sync(lambda: self.authentication.agent(request.headers.get("authorization")))
            request.scope["qorqut.auth"] = actor
            if actor.delegation_assignment_id is not None:
                raise DomainError("forbidden", "A delegated worker cannot control the parent dispatcher")
            body = await read_json(request, limit=8192)
            fields = {"registration_id", "consumer_id"}
            if parts[-1] in {"poll", "fail"}:
                fields |= {"assignment_id", "generation"}
            if parts[-1] == "fail":
                fields.add("reason")
            if parts[-1] == "poll":
                fields |= {"runtime_thread_id", "turn_number", "turn_usage", "reset_runtime_thread"}
            optional = ({"reason"} if parts[-1] == "fail" else
                        {"runtime_thread_id", "turn_number", "turn_usage", "reset_runtime_thread"}
                        if parts[-1] == "poll" else set())
            optional |= {"binding_generation"}
            checked_fields(body, fields | {"binding_generation"}, fields - optional)
            if body["registration_id"] != actor.registration_id:
                raise DomainError("forbidden", "Dispatcher registration is not bound to this credential")
            context = await anyio.to_thread.run_sync(partial(self.runtime.agent_context, actor.principal,
                session_registration_id=actor.registration_id))
            if 'binding_generation' in body and (type(body['binding_generation']) is not int or body['binding_generation']<0):
                raise DomainError('validation_error','Binding generation must be a nonnegative integer')
            if 'binding_generation' in body:
                context = replace(context,inbox_session_id=body['consumer_id'],inbox_generation=body['binding_generation'])
            if parts[-1] == "claim":
                call = partial(self.runtime.delegation_operations.claim_next_for_dispatch,
                    context, body["registration_id"], body["consumer_id"])
            elif parts[-1] == "poll":
                call = partial(self.runtime.delegation_operations.poll_worker, context,
                    body["registration_id"], body["consumer_id"], body["assignment_id"], body["generation"],
                    runtime_thread_id=body.get("runtime_thread_id"), turn_number=body.get("turn_number"),
                    turn_usage=body.get("turn_usage"), reset_runtime_thread=body.get("reset_runtime_thread", False))
            else:
                call = partial(self.runtime.delegation_operations.dispatch_failed, context,
                    body["registration_id"], body["consumer_id"], body["assignment_id"], body["generation"],
                    reason=body.get("reason", "Codex worker execution failed"))
            data = await anyio.to_thread.run_sync(call)
            result = response(OperationResult.ok(data, request_id=request.scope.get("qorqut.request_id", new_id())))
            result.headers["Cache-Control"] = "no-store"
            return result
        if request.method == "POST" and parts == ["agent", "inbox", "recovery"]:
            # The one retained helper wake: a prepared context handoff is announced to its own exact native session through the
            # input arbiter. It is not an inbox event and acknowledges nothing; pending inbox work is announced by the backend.
            await anyio.to_thread.run_sync(self.runtime.require_authority)
            actor = await anyio.to_thread.run_sync(lambda: self.authentication.agent(request.headers.get("authorization")))
            request.scope["qorqut.auth"] = actor
            body = await read_json(request, limit=8192)
            fields = {"registration_id", "consumer_id", "notification_id", "runtime"}
            checked_fields(body, fields | {"owner", "binding_generation"}, fields)
            if body["registration_id"] != actor.registration_id:
                raise DomainError("forbidden", "Recovery registration is not bound to this credential")
            try:
                if str(uuid.UUID(body["notification_id"])) != body["notification_id"]:
                    raise ValueError
            except (ValueError, TypeError, AttributeError):
                raise DomainError("validation_error", "Recovery notification requires its episode UUID")
            await anyio.to_thread.run_sync(partial(self.runtime.agent_context, actor.principal, diagnostic=True))  # the identity must resolve
            nudges = self.runtime.inbox_nudges
            if nudges is None:
                raise DomainError("inbox_delivery_unavailable", "Native input is not running", retryable=True)
            call = partial(nudges.recovery_notice, actor.principal.id, body["notification_id"], consumer_id=body["consumer_id"])
            data = await anyio.to_thread.run_sync(call)
            return response(OperationResult.ok(data, request_id=new_id()))
        if request.method == "POST" and parts == ["agent", "attention-hook"]:
            await anyio.to_thread.run_sync(self.runtime.require_authority)
            actor = await anyio.to_thread.run_sync(lambda: self.authentication.agent(request.headers.get("authorization")))
            request.scope["qorqut.auth"] = actor
            # A notes report carries up to twenty paths (``qorqut.notes_hook``); every other action stays small.
            body = await read_json(request, limit=128 * 1024)
            checked_fields(body, {'registration_id', 'session_id', 'action', 'claim', 'project_folder', 'paths'},
                           {'registration_id', 'session_id', 'action'})
            if body['registration_id'] != actor.registration_id:
                raise DomainError('forbidden', 'Attention hook registration does not match credential')
            action = body['action']
            if action == 'notes-written':
                checked_fields(body, {'registration_id', 'session_id', 'action', 'project_folder', 'paths'},
                               {'registration_id', 'session_id', 'action', 'project_folder', 'paths'})
                from qorqut import notes_hook
                context = await anyio.to_thread.run_sync(partial(self.runtime.agent_context, actor.principal))
                value = await anyio.to_thread.run_sync(partial(notes_hook.report, self.runtime, context,
                    body['session_id'], body['project_folder'], body['paths']))
                return response(OperationResult.ok({'result': value}, request_id=new_id()))
            checked_fields(body, {'registration_id', 'session_id', 'action', 'claim'},
                           {'registration_id', 'session_id', 'action'})
            attention = self.runtime.attention_runtime
            if action == 'claim':
                call = partial(attention.hook_claim, actor.principal.id, actor.registration_id, body['session_id'])
            elif action in ('begin', 'settle'):
                claim = body.get('claim')
                keys = {'id', 'claim_token', 'claim_consumer_id', 'claim_binding_generation',
                        'focus_generation', 'revision'}
                if not isinstance(claim, dict) or not keys.issubset(claim) or claim['claim_consumer_id'] != body['session_id']:
                    raise DomainError('validation_error', 'Invalid attention hook claim')
                call = partial(attention.hook_begin if action == 'begin' else attention.hook_settle,
                               actor.principal.id, actor.registration_id, claim)
            else:
                raise DomainError('validation_error', 'Invalid attention hook action')
            await anyio.to_thread.run_sync(partial(self.runtime.agent_context, actor.principal, diagnostic=True))  # the identity must resolve
            value = await anyio.to_thread.run_sync(call)
            return response(OperationResult.ok({'result': value}, request_id=new_id()))
        if request.method == "POST" and parts == ["agent", "checkpoint"]:
            await anyio.to_thread.run_sync(self.runtime.require_authority)
            actor = await anyio.to_thread.run_sync(lambda: self.authentication.agent(request.headers.get("authorization")))
            request.scope["qorqut.auth"] = actor
            body = await read_json(request, limit=8192)
            checked_fields(body, {"registration_id","session_id","turn_id","allow_correction","claim_id","binding_generation","focus_only"},
                           {"registration_id","session_id","turn_id"})
            body.pop("focus_only", None)  # Sent by hooks installed before the Focus review was removed; ignored.
            if body["registration_id"] != actor.registration_id:
                raise DomainError("forbidden", "Checkpoint registration is not bound to this credential")
            context = await anyio.to_thread.run_sync(partial(self.runtime.agent_context, actor.principal, diagnostic=True))
            value = await anyio.to_thread.run_sync(partial(self.runtime.checkpoints.check, context, **body))
            return response(OperationResult.ok(value, request_id=new_id()))
        if request.method == "POST" and parts == ["agent", "connector-gate"]:
            await anyio.to_thread.run_sync(self.runtime.require_authority)
            actor = await anyio.to_thread.run_sync(lambda: self.authentication.agent(request.headers.get("authorization")))
            request.scope["qorqut.auth"] = actor
            body = await read_json(request, limit=65536)
            checked_fields(body, {"registration_id", "session_id", "tool_name", "tool_input"},
                           {"registration_id", "session_id", "tool_name", "tool_input"})
            if body["registration_id"] != actor.registration_id:
                raise DomainError("forbidden", "Connector approval is not bound to this credential")
            from qorqut import connector_gate
            context = await anyio.to_thread.run_sync(partial(self.runtime.agent_context, actor.principal))
            value = await anyio.to_thread.run_sync(partial(connector_gate.check, self.runtime, context,
                                                           body["tool_name"], body["tool_input"]))
            return response(OperationResult.ok(value, request_id=new_id()))
        if request.method == "POST" and parts == ["agent", "extension-deliveries"]:
            await anyio.to_thread.run_sync(self.runtime.require_authority)
            actor = await anyio.to_thread.run_sync(lambda: self.authentication.agent(request.headers.get("authorization")))
            request.scope["qorqut.auth"] = actor
            body = await read_json(request, limit=65536)
            checked_fields(body, {"registration_id", "session_id", "point", "deliveries"},
                           {"registration_id", "session_id", "point", "deliveries"})
            if body["registration_id"] != actor.registration_id:
                raise DomainError("forbidden", "Extension deliveries are not bound to this credential")
            await anyio.to_thread.run_sync(partial(self.runtime.agent_context, actor.principal, diagnostic=True))
            value = await anyio.to_thread.run_sync(partial(self._extension_deliveries, actor, body))
            return response(OperationResult.ok(value, request_id=new_id()))
        if request.method != "POST" or parts not in (["agent", "bootstrap"], ["agent", "bootstrap", "receipt"]):
            raise DomainError("not_found", "Agent endpoint is not registered")
        await anyio.to_thread.run_sync(self.runtime.require_authority)
        actor = await anyio.to_thread.run_sync(lambda: self.authentication.agent(request.headers.get("authorization")))
        request.scope["qorqut.auth"] = actor
        body = await read_json(request, limit=8192)
        fields = {"registration_id", "session_id", "event"}
        if len(parts) == 2:
            checked_fields(body, fields | {"last_effective_config_id", "runtime"}, fields)
            method = self.runtime.resolver.bootstrap
        else:
            fields |= {"effective_config_id", "bundle_hash", "emitted_at"}
            checked_fields(body, fields, fields)
            method = self.runtime.resolver.record_delivery
        if body["registration_id"] != actor.registration_id:
            raise DomainError("forbidden", "Bootstrap registration is not bound to this credential")
        await anyio.to_thread.run_sync(partial(self.runtime.agent_context, actor.principal, diagnostic=True))  # the identity must resolve
        value = await anyio.to_thread.run_sync(partial(method, actor.principal, **body))
        if len(parts) == 2 and value.get('ready') and self.runtime.activity:
            context = await anyio.to_thread.run_sync(partial(self.runtime.agent_context, actor.principal))
            value['activity_available'] = await anyio.to_thread.run_sync(partial(self.runtime.activity.register_session, context,
                body['registration_id'], body['session_id'], body.get('runtime','claude-code')))
        if len(parts) == 2 and value.get('ready') and value.get('inbox_available'):
            context = await anyio.to_thread.run_sync(partial(self.runtime.agent_context, actor.principal))
            def bind_native():
                from qorqut.bootstrap.native_binding import NativeBindingAdapter
                with self.runtime.database.read() as uow:
                    old = uow.connection.execute('SELECT binding_json,generation,consumer_id FROM native_session_owners WHERE agent_id=?', (actor.principal.id,)).fetchone()
                adapter = getattr(self.runtime, 'native_binding_adapter', None) or NativeBindingAdapter(self.runtime)
                try:
                    binding, state = adapter.verify(actor.principal.id, body['registration_id'], body['session_id'],
                        previous=json.loads(old['binding_json']) if old else None)
                except DomainError:
                    # The current owner's own session whose native process cannot be verified now keeps its owner row
                    # and binding unchanged; any other session is refused.
                    if old and old['consumer_id'] == body['session_id']:
                        binding, state = None, 'unknown'
                    else:
                        raise
                return self.runtime.inbox.start_session(context, body['registration_id'], body['session_id'], body['event'],
                    binding=binding, old_state=state, expected_generation=old['generation'] if old else 0)
            try:
                ownership = await anyio.to_thread.run_sync(bind_native)
                value.update(ownership)
            except DomainError as error:
                if error.code not in {'inbox_binding_required','inbox_binding_ambiguous','inbox_session_superseded','inbox_generation_stale','inbox_selection_required'}:
                    raise
                value['inbox_available'] = False
                value['inbox_binding_error'] = error.code
        if len(parts) == 2 and value.get('ready') and 'mandatory_context' in value:
            from qorqut.service.environment import bootstrap_environment
            context = await anyio.to_thread.run_sync(partial(self.runtime.agent_context, actor.principal))
            value['environment'] = await anyio.to_thread.run_sync(
                partial(bootstrap_environment, self.runtime, context))
        if len(parts) == 2 and value.get('ready'):
            # The start and owner-message texts of the agent's extensions; the key is absent when there is none, so the
            # answer is unchanged for an agent with no extension in effect.
            hooks = await anyio.to_thread.run_sync(partial(self._extension_hook_entries, actor.principal.id))
            if hooks:
                value['extension_hooks'] = hooks
        return response(OperationResult.ok(value, request_id=new_id()))

    def _extension_hook_entries(self, agent_id):
        from qorqut import extension_hooks
        registry = getattr(self.runtime, 'extension_registry', None)
        entries = extension_hooks.entries_for(registry, agent_id)
        hooks = {}
        for point in ('start', 'owner_message'):
            chosen = [entry for entry in entries if entry.at == point]
            if chosen:
                hooks[point] = extension_hooks.hook_entries(chosen)
        return hooks

    def _extension_deliveries(self, actor, body):
        """Record what the start hook delivered. Each item must be an entry at that point of an extension in effect for
        the agent now, with the digest of its text."""
        from qorqut import extension_hooks
        point, items, session = body['point'], body['deliveries'], body['session_id']
        if (point not in ('start', 'owner_message') or not isinstance(items, list) or not items
                or not isinstance(session, str) or not 1 <= len(session) <= 200):
            raise DomainError('validation_error', 'Extension deliveries need a start point, a session and a list of deliveries')
        seen = set()
        for item in items:
            if (not isinstance(item, dict) or set(item) != {'extension_id', 'entry_id', 'place', 'text_sha256'}
                    or not all(isinstance(item[key], str) for key in item) or item['place'] not in ('shown', 'rest_file')):
                raise DomainError('validation_error', 'Invalid extension delivery')
            if (item['extension_id'], item['entry_id']) in seen:
                # One row per own entry per call: an entry is delivered once at a point.
                raise DomainError('validation_error', 'An entry is named twice in one call')
            seen.add((item['extension_id'], item['entry_id']))
        registry = getattr(self.runtime, 'extension_registry', None)
        current = {(entry.extension_id, entry.entry_id): extension_hooks.text_digest(entry.text)
                   for entry in extension_hooks.entries_for(registry, actor.principal.id, point)}
        accepted = [item for item in items if current.get((item['extension_id'], item['entry_id'])) == item['text_sha256']]
        if accepted:
            from qorqut_operations.contracts import utc_now
            with self.runtime.database.transaction(operation="agent.extension_deliveries") as uow:
                self.runtime.application.ensure_writes_open(uow)
                extension_hooks.record(uow.connection, actor.principal.id, point, accepted, at=utc_now(),
                                       session_id=body['session_id'])
        return {'recorded': len(accepted)}
