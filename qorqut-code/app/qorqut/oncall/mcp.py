"""``/mcp/oncall``: the On-call session's own small tool server.

Its bearer credential resolves here and nowhere else (``Authentication.oncall_session``), and no other credential resolves
here. ``initialize``, ``ping`` and ``tools/list`` need only that credential, because the tool list is read before the
session is active; every tool call is also checked against the running session. A result is cut to the size a harness
accepts, and says so.
"""

import json
import logging

import anyio
from mcp import types
from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
from mcp.server.auth.provider import AccessToken
from mcp.server.lowlevel import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.server.transport_security import TransportSecuritySettings
from starlette.requests import Request

from qorqut_operations.contracts import DomainError, new_id
from qorqut.transport import mcp_presentation
from qorqut.transport.results import failure

LOG = logging.getLogger(__name__)
SERVER_NAME = "qorqbot"
SCOPE = "oncall-session"


def result_text(value) -> str:
    """One tool result as sent: within ``RESULT_CHARACTER_BUDGET``, with what was cut named."""
    limit = mcp_presentation.RESULT_CHARACTER_BUDGET
    if isinstance(value, str):
        text = value
    else:
        # Cuts the largest lists and texts and names them in ``result_cut``.
        bounded, _ = mcp_presentation.bound(value, budget=limit)
        text = json.dumps(bounded, ensure_ascii=False, separators=(",", ":"), default=str)
    if len(text) <= limit:
        return text
    note = f"\n[Cut: the result has {len(text)} characters. Ask for less: a smaller limit or a narrower question.]"
    return text[:limit - len(note)] + note


class OnCallMcp:
    def __init__(self, parts, authentication, origins, gate, tools):
        self.parts, self.authentication, self.origins, self.gate = parts, authentication, origins, gate
        self.tools = {tool.name: tool for tool in tools}
        if len(self.tools) != len(tools):
            raise ValueError("Two On-call tools have one name")
        self.server = Server(SERVER_NAME, version="1.0.0")
        self.manager = StreamableHTTPSessionManager(self.server, json_response=True,
            security_settings=TransportSecuritySettings(enable_dns_rebinding_protection=False),
            session_idle_timeout=3600, max_request_body_size=2 * 1024 * 1024)

        # Only these two handlers: the server advertises the tools capability and nothing else.
        @self.server.list_tools()
        async def list_tools():
            return [types.Tool(name=tool.name, description=tool.description, inputSchema=dict(tool.input_schema))
                    for tool in self.tools.values()]

        @self.server.call_tool(validate_input=False)
        async def call_tool(name, arguments):
            actor = self.server.request_context.request.scope["qorqut.auth"]
            return await anyio.to_thread.run_sync(self.call, actor, name, arguments)

    def call(self, actor, name, arguments) -> types.CallToolResult:
        try:
            self.parts.require_authority()
            session = self.gate.require(actor.oncall_session_id)
            tool = self.tools.get(name)
            if tool is None:
                raise DomainError("not_found", f"There is no tool named {name}")
            value = tool.handler(session, dict(arguments or {}))
            text = result_text(value)
        except DomainError as error:
            value = {"status": "error", "error": error.to_dict()}
            text = result_text(value)
        except Exception:
            reference = new_id()
            LOG.exception("On-call tool %s failed: %s", name, reference)
            value = {"status": "error", "error": {"code": "internal_error", "correlation_id": reference,
                                                  "message": "The tool failed"}}
            text = result_text(value)
        return types.CallToolResult(content=[types.TextContent(type="text", text=text)],
                                    isError=isinstance(value, dict) and value.get("status") == "error")

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return
        request = Request(scope, receive)
        try:
            self.origins.validate(request)
            if request.query_params:
                raise DomainError("invalid_request", "MCP does not accept query credentials or identity selectors")
            authorization = request.headers.get("authorization")

            def admit():
                self.parts.require_authority()
                return self.authentication.oncall_session(authorization)

            actor = await anyio.to_thread.run_sync(admit)
            scope["qorqut.auth"] = actor
            scope["user"] = AuthenticatedUser(AccessToken(token=actor.credential_id, client_id=actor.credential_id,
                scopes=[SCOPE], subject=actor.principal.id, claims={"iss": "qorqut"}))
            await self.manager.handle_request(scope, receive, send)
        except DomainError as error:
            await failure(error, new_id())(scope, receive, send)
        except Exception:
            request_id = new_id()
            LOG.exception("On-call MCP transport failed: %s", request_id)
            await failure(DomainError("internal_error", "The request failed; use its correlation ID for diagnosis"),
                          request_id)(scope, receive, send)
