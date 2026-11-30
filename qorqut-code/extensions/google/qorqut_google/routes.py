"""The owner's Google card in Settings > Connections: the state, and Disconnect. There is no connect button; set-up is Ordubashy's.

``GET /api/root/extensions/google/setup`` answers ``{"state", "note", "email"?, "connected_at"?, "problem"?}``; ``POST`` with
``{"action": "disconnect"}`` removes the connection and answers the new state. Owner only, after the host's cookie, Origin and
CSRF checks; a bearer credential is refused."""
from __future__ import annotations

from qorqut_operations.contracts import DomainError

BASE = ("root", "extensions", "google")


def _owner(api, request, actor):
    if request.headers.get("authorization") is not None:
        raise DomainError("forbidden", "Google is managed from the owner's dashboard")
    context, _ = api.context(actor)
    with api.runtime.database.read() as uow:
        owner = uow.repository("installation").get("service")
    if context.principal_kind != "human" or not owner or owner["owner_principal_id"] != context.principal_id:
        raise DomainError("forbidden", "Only the installation owner can manage the Google connection")


def _setup(extension):
    if extension.setup is None:
        raise DomainError("operation_unavailable", "Google is not part of this installation")
    return extension.setup


def _answer(api, data, request_id):
    from qorqut_operations.contracts import OperationResult
    from qorqut.transport.http import response
    result = response(OperationResult.ok(data, request_id=request_id), statuses=api.statuses)
    result.headers["Cache-Control"] = "private, no-store"
    return result


def change(extension, body) -> dict:
    setup = _setup(extension)
    if not isinstance(body, dict) or set(body) != {"action"} or body["action"] != "disconnect":
        raise DomainError("validation_error", "Send action disconnect")
    return setup.disconnect()


def owner_routes(extension):
    async def status(api, request, actor, request_id):
        import anyio
        _owner(api, request, actor)
        return _answer(api, await anyio.to_thread.run_sync(lambda: _setup(extension).status()), request_id)

    async def post(api, request, actor, request_id):
        import anyio
        from qorqut.transport.http import read_json
        _owner(api, request, actor)
        body = await read_json(request, limit=1024)
        return _answer(api, await anyio.to_thread.run_sync(lambda: change(extension, body)), request_id)

    from qorqut.extensions import OwnerRoute
    return (OwnerRoute("GET", (*BASE, "setup"), status), OwnerRoute("POST", (*BASE, "setup"), post))
