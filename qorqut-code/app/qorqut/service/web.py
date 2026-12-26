from contextlib import AsyncExitStack, asynccontextmanager
from itertools import takewhile
import logging
from pathlib import Path
import re

import anyio
from starlette.applications import Starlette
from starlette.middleware.gzip import GZipMiddleware
from starlette.requests import Request
from starlette.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import BaseRoute, Match, Mount, NoMatchFound, Route
from starlette.staticfiles import StaticFiles

from qorqut_operations.contracts import DomainError, OperationResult, new_id
from qorqut_operations.records.public_ids import is_public
from qorqut.service.stylesheets import JOINED, Stylesheets
from qorqut.transport.auth import Authentication, OriginPolicy
from qorqut.transport.http import HTTPAPI
from qorqut.transport.mcp import MCPTransport
from qorqut.transport.results import failure, response

logger = logging.getLogger(__name__)

UUID_SELECTOR = re.compile(r"[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")
FILE_VIEWER_PATH = "/files/view"
# The sandboxed, script-less HTML preview frame inherits this policy and needs the inline styles.
FILE_VIEWER_POLICY = ("default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
                      "media-src 'self'; connect-src 'self'; frame-src 'self'; base-uri 'none'; form-action 'none'")
CORE_NAMESPACES = ("/api", "/mcp", "/health", "/js", "/css", "/icons", "/extensions")
# Server-Timing entry, scope key after "qorqut.", format
TIMINGS = (("total", "total_ms", ".1f"), ("db", "db_ms", ".1f"), ("units", "units", ""), ("body", "response_bytes", ""),
           ("db_wait", "db_wait_ms", ".1f"), ("db_read", "db_read_ms", ".1f"), ("db_write", "db_write_ms", ".1f"),
           # Waits for a worker thread and then for the event loop, and walks of the whole instruction tree; each summed.
           ("queue", "queue_ms", ".1f"), ("resume", "resume_ms", ".1f"), ("files", "files_ms", ".1f"))


def _refused(message):
    return DomainError("invalid_installation", message)


def _within(path, prefix):
    return path == prefix or path.startswith(prefix.rstrip("/") + "/")


def _route_claim(owner, route):
    """``(path, subtree)``: a parameter, a ``Mount`` or ``prefix`` reserves everything beneath the static part."""
    path = getattr(route, "path", None)
    if not isinstance(path, str) or not path.startswith("/") or "//" in path or ".." in path.split("/"):
        raise _refused(f"{owner} has a route without an inspectable absolute path")
    segments = path.split("/")
    static = list(takewhile(lambda segment: not {"{", "}"} & set(segment), segments))
    parameter = "".join(segments[len(static):][:1])
    if parameter and not (parameter.startswith("{") and parameter.endswith("}")):
        raise _refused(f"{owner} route {path} mixes a parameter into a path segment")
    if not (parameter or getattr(route, "prefix", False) or isinstance(route, Mount)):
        return path, False
    claim = "/".join(static).rstrip("/")
    if not claim:
        raise _refused(f"{owner} route {path} would reserve the whole site")
    return claim, True


def _reserve_extension_routes(extensions, contributions, core_routes):
    claimed = [("core " + namespace, namespace, True) for namespace in CORE_NAMESPACES]
    claimed += [("core " + route.path, *_route_claim("core", route)) for route in core_routes]
    for extension, contribution in zip(extensions, contributions):
        owner, own = "Extension " + extension.id, []
        for route in contribution.routes:
            path, subtree = _route_claim(owner, route)
            for name, other, other_subtree in claimed:
                if path == other or subtree and _within(other, path) or other_subtree and _within(path, other):
                    raise _refused(f"{owner} route {path} overlaps {name}")
            claimed.append((f"{owner} route {path}", path, subtree))
            own.append((path, subtree))
        for rule in contribution.framing:
            if not any(_within(rule.path, path) if subtree else rule.path == path and not rule.prefix for path, subtree in own):
                raise _refused(f"{owner} frame rule {rule.path} is not covered by its own routes")


class ServiceBoundary:
    SAME_ORIGIN_FRAMED = frozenset({FILE_VIEWER_PATH, "/tables/view", "/api/root/files/pdf", "/api/root/files/page"})

    def __init__(self, app, origins, *, frame_rules=()):
        self.app, self.origins, self.frame_rules = app, origins, tuple(frame_rules)

    def framed(self, path):
        return next((rule.origin for rule in self.frame_rules
                     if path == rule.path or rule.prefix and path.startswith(rule.path + "/")), None)

    def _headers(self, scope):
        path = scope.get("path", "")
        yield "x-content-type-options", "nosniff"
        yield "referrer-policy", "no-referrer"
        origin = self.framed(path)
        if not origin:
            same = path in self.SAME_ORIGIN_FRAMED
            yield "x-frame-options", "SAMEORIGIN" if same else "DENY"
            origin = "'self'" if same else "'none'"
        yield "content-security-policy", "frame-ancestors " + origin
        if path.startswith(("/js/", "/css/")):
            yield "cache-control", "no-cache"
        if (path.startswith("/api/") and path != "/api/root/events"
                and not f"{scope.get('qorqut.transport_operation')}.".startswith("agent.")):
            timing = [f"{name};dur={scope.get('qorqut.' + key, 0):{form}}" for name, key, form in TIMINGS]
            if etag := scope.get("qorqut.etag"):
                timing.append(f"etag;desc={etag}")
            yield "server-timing", ", ".join(timing)

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        try:
            self.origins.validate(Request(scope))
        except DomainError as exc:
            return await failure(exc, new_id())(scope, receive, send)

        async def send_with_headers(message):
            if message["type"] == "http.response.start":
                added = [(name.encode(), value.encode("ascii")) for name, value in self._headers(scope)]
                message["headers"] = [*message.get("headers", ()), *added]
            await send(message)
        return await self.app(scope, receive, send_with_headers)


class SelectiveGZip:
    """Agent tooling, MCP and event streams never reach ``GZipMiddleware``: it holds the head of an answer back until its first byte."""

    def __init__(self, app):
        self.app, self.compressed = app, GZipMiddleware(app, minimum_size=1024)

    async def __call__(self, scope, receive, send):
        compress = scope["type"] == "http" and self._compressible(scope.get("path", ""))
        await (self.compressed if compress else self.app)(scope, receive, send)

    @staticmethod
    def _compressible(path):
        if not path.startswith("/api/"):
            return path in ("/", "/app.css") or path.startswith(("/js/", "/css/", "/extensions/"))
        area, *rest = path.removeprefix("/api/").strip("/").split("/")
        if area != "root":
            return area != "agent"
        # "speech" is On-call's voice: sound sent as it is made, which compression would hold back.
        return not (rest[:1] in (["terminal"], ["terminals"], ["workspace-terminal"], ["events"])
                    or rest[:2] in (["oncall", "events"], ["oncall", "speech"], ["files", "download"])
                    or rest[:1] == ["agents"] and (rest[2:3] == ["browser-live"] or rest[2:] == ["chat", "events"]))


class MCPRoute(BaseRoute):
    """``Mount`` would redirect the path without a slash."""

    def __init__(self, transport, path):
        self.transport, self.paths = transport, {path, path + "/"}

    def matches(self, scope):
        found = scope["type"] == "http" and scope["path"] in self.paths
        return Match.FULL if found else Match.NONE, {}

    async def handle(self, scope, receive, send):
        await self.transport(scope, receive, send)

    def url_path_for(self, name, **path_params):
        raise NoMatchFound(name, path_params)


async def _stop_agent_client_sign_ins():
    """Never raises: the runtime must stop whatever happens here."""
    from qorqut import agent_cli_sign_in
    try:
        with anyio.move_on_after(agent_cli_sign_in.STOP_ALL_BUDGET + 4, shield=True):
            await anyio.to_thread.run_sync(agent_cli_sign_in.stop_all, abandon_on_cancel=True)
    except Exception:
        logger.exception("Stopping the agent client sign-ins failed")


async def _prepare_agent_browsers(runtime):
    from qorqut.browser.setup import ensure_all, loop_wait
    backoff = {}
    while True:
        card = None
        try:
            card = await anyio.to_thread.run_sync(ensure_all, runtime, backoff, abandon_on_cancel=True)
        except Exception:
            logger.exception("Automatic agent browser setup failed")
        await anyio.sleep(loop_wait(card))


def _not_found(message):
    return failure(DomainError("not_found", message))


def _file(path, cache="no-store", headers=(), **options):
    return FileResponse(path, headers={"Cache-Control": cache, **dict(headers)}, **options)


def create_app(runtime, *, origins, bootstrap_token="", dashboard_root=None,
               authentication=None, compatibility=None, terminals=None, manage_lifecycle=True,
               agent_only=False):
    origins = OriginPolicy(origins)
    authentication = authentication or Authentication(runtime.database, runtime.paths, bootstrap_token=bootstrap_token,
                                                      integration_adapter=runtime.selection.integration_adapter)
    api = HTTPAPI(runtime, authentication, origins, compatibility=compatibility, terminals=terminals)
    common = runtime, authentication, origins
    transports = {"/mcp": MCPTransport(*common)}
    if not agent_only:
        from qorqut.oncall.service import mcp_transport
        from qorqut.transport.expert_mcp import ExpertSessionCaller
        from qorqut.transport.owner_mcp import OwnerSessionCaller
        transports["/mcp/owner"] = MCPTransport(*common, caller=OwnerSessionCaller(runtime, authentication))
        transports["/mcp/expert"] = MCPTransport(*common, caller=ExpertSessionCaller(runtime, authentication))
        oncall = mcp_transport(*common)
        if oncall is not None:  # None while On-call is not composed
            transports["/mcp/oncall"] = oncall
    if dashboard_root is None:
        from qorqut.installation import component
        dashboard_root = component(runtime.paths, "dashboard")
    root = Path(dashboard_root).resolve()
    stylesheets = Stylesheets(root)

    @asynccontextmanager
    async def lifespan(app):
        async with AsyncExitStack() as stack:  # unwinds newest first
            if manage_lifecycle:
                try:
                    await anyio.to_thread.run_sync(runtime.start)
                except Exception as error:
                    app.state.start_error = error  # ``main`` derives the exit code from it
                    raise
                stack.push_async_callback(lambda: anyio.to_thread.run_sync(runtime.stop))
            stack.push_async_callback(_stop_agent_client_sign_ins)
            for transport in transports.values():
                await stack.enter_async_context(transport.manager.run())
            if manage_lifecycle:
                browsers = await stack.enter_async_context(anyio.create_task_group())
                browsers.start_soon(_prepare_agent_browsers, runtime)
            yield
            if manage_lifecycle:
                browsers.cancel_scope.cancel()

    async def index(request):
        if "token" in request.query_params:
            return RedirectResponse("/", status_code=303)
        return HTMLResponse(await anyio.to_thread.run_sync(stylesheets.index), headers={"Cache-Control": "no-store"})

    async def joined_css(request):
        joined = await anyio.to_thread.run_sync(stylesheets.joined)
        if joined is None:
            return _not_found("The stylesheets are served one by one")
        body, etag = joined
        if request.headers.get("if-none-match") == etag:
            return Response(status_code=304, headers={"ETag": etag})
        return Response(body, media_type="text/css", headers={"ETag": etag})

    async def tables_view(request):
        query = request.query_params
        keys = sorted(key for key, _ in query.multi_items())
        if keys not in (["table_id"], ["project_id", "table_id"]) or not all(
                UUID_SELECTOR.fullmatch(value) or is_public(value) for value in query.values()):
            return JSONResponse({"status": "error", "error": {"code": "invalid_request",
                "message": "Use /tables/view?table_id=<table id> with an optional project_id=<project id>."}},
                status_code=400, headers={"Cache-Control": "no-store"})
        return _file(root / "tables-view.html")

    async def app_css(request):
        return _file(root / "app.css", "no-cache", media_type="text/css")

    async def service_worker(request):
        worker = root / "sw.js"
        if not worker.is_file():
            return _not_found("The dashboard service worker is not installed")
        return _file(worker, "no-cache", media_type="text/javascript")

    async def file_viewer_page(request):
        page = root / "file-viewer.html"
        if not page.is_file():
            return _not_found("The file viewer is not installed")
        return _file(page, headers={"Content-Security-Policy": FILE_VIEWER_POLICY})

    async def liveness(request):
        return JSONResponse({"live": True}, headers={"Cache-Control": "no-store"})

    async def readiness(request):
        try:
            await anyio.to_thread.run_sync(runtime.require_authority)
            from qorqut.installation import app_manifest
            manifest = app_manifest()
            return response(OperationResult.ok({"ready": True, "service": "qorqut",
                "release_id": manifest["release_id"] if manifest else None}, request_id=new_id()))
        except DomainError as exc:
            return failure(exc)

    async def api_request(request):
        return await api(request)

    async def agent_request(request):
        request.path_params["path"] = request.url.path.removeprefix("/api/")
        return await api(request)

    async def extension_asset(request):
        path = runtime.selection.asset_file(request.path_params["extension_id"], request.path_params["asset_name"])
        if path is None:
            return _not_found("Endpoint is not registered")
        kinds = {".js": "text/javascript", ".css": "text/css"}
        return _file(path, "no-cache", media_type=kinds.get(path.suffix, "application/octet-stream"))

    asset_routes = []
    if agent_only:
        routes = [Route("/api/agent/" + path, agent_request, methods=["POST"])
                  for path in ("readiness", "bootstrap", "bootstrap/receipt", "bootstrap/check", "extension-deliveries")]
    else:
        asset_routes = [Route("/extensions/{extension_id}/assets/{asset_name}", extension_asset, methods=["GET", "HEAD"])]
        routes = [Route("/", index), Route("/tables/view", tables_view), Route("/app.css", app_css), Route(JOINED, joined_css),
                  Route("/sw.js", service_worker), Route(FILE_VIEWER_PATH, file_viewer_page),
                  Route("/health/live", liveness), Route("/health/ready", readiness),
                  Route("/api/{path:path}", api_request, methods=["GET", "POST", "DELETE"]),
                  Mount("/icons/task-types", StaticFiles(directory=root / "icons/task-types", check_dir=False)),
                  *(Mount("/" + name, StaticFiles(directory=root / name)) for name in ("js", "css"))]
    extensions = runtime.selection.extensions
    contributions = [extension.web(api, agent_only=agent_only) for extension in extensions]
    _reserve_extension_routes(extensions, contributions, routes)
    # Extension handlers do their own owner and bearer checks.
    application = Starlette(lifespan=lifespan, routes=[
        *(MCPRoute(transport, path) for path, transport in transports.items()),
        *(route for contribution in contributions for route in contribution.routes), *asset_routes, *routes])
    state = application.state
    state.runtime, state.authentication = runtime, authentication
    state.mcp, state.owner_mcp, state.expert_mcp, state.oncall_mcp = map(
        transports.get, ("/mcp", "/mcp/owner", "/mcp/expert", "/mcp/oncall"))
    state.http_api = api
    application.add_middleware(ServiceBoundary, origins=origins,
                               frame_rules=[rule for contribution in contributions for rule in contribution.framing])
    # Added last, so outermost.
    application.add_middleware(SelectiveGZip)
    return application
