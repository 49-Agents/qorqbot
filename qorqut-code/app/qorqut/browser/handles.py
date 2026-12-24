"""Small MCP references to persisted, identity-bound browser reservations.

Handles are references, not bearer credentials. The underlying queue remains the
ownership authority; a handle never looks up or adopts a newer lease.
"""
import json

from qorqut_operations.contracts import DomainError


_PRIVATE = {"turn_id", "lease_id", "turn_token"}
_SELECTORS = {"consumer_id", "browser_key"}


class BrowserHandles:
    def __init__(self, access):
        self.access = access
        self.database = access.runtime.database

    def call(self, actor, action, body):
        if any(body.get(key) is not None for key in _PRIVATE):
            raise DomainError("validation_error", "Use a browser handle; lease credentials are managed by the server")
        return self._native(actor, action, body)

    def _native(self, actor, action, body):
        """A native handle only names a lease-free configured browser session: the caller's own, or the managed desktop the
        configured Ordubashy selected (the handle itself carries that choice)."""
        handle = body.get("handle")
        if handle is None or action == "acquire":
            if handle is not None:
                raise DomainError("validation_error", "Acquire does not accept an existing handle")
            return self.access.worker(actor, action, body)
        with self.database.read() as uow:
            row = uow.connection.execute("SELECT * FROM browser_handles WHERE id=?", (handle,)).fetchone()
        if row is not None and json.loads(row["arguments_json"]).get("coordinator"):
            # A former project-browser lease; projects have no browsers any more.
            raise DomainError("stale_browser_handle", "This browser handle named a project browser, which no longer exists")
        if self.access.native_target(actor.principal.id, handle) is None:
            # Handles issued before configured browsers became lease-free stay usable by their principal.
            if row is None or json.loads(row["binding_json"]).get("principal_id") != actor.principal.id:
                raise DomainError("forbidden", "Browser handle is unavailable for this caller")
        arguments = {key: value for key, value in body.items() if key != "handle"}
        return self.access.worker(actor, action, arguments, handle=handle)
