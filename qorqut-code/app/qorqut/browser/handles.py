import json

from qorqut_operations.contracts import DomainError


class BrowserHandles:
    def __init__(self, access):
        self.access, self.database = access, access.runtime.database

    def call(self, actor, action, body):
        if any(body.get(key) is not None for key in ("turn_id", "lease_id", "turn_token")):
            raise DomainError("validation_error", "Use a browser handle; lease credentials are managed by the server")
        handle = body.get("handle")
        if action == "acquire" and handle is not None:
            raise DomainError("validation_error", "Acquire does not accept an existing handle")
        if handle is None:
            return self.access.worker(actor, action, body)
        # Handles are derived, not stored; rows are what older versions saved, and stay usable by their principal.
        with self.database.read() as uow:
            row = uow.connection.execute("SELECT * FROM browser_handles WHERE id=?", (handle,)).fetchone()
        if row is not None and json.loads(row["arguments_json"]).get("coordinator"):
            raise DomainError("stale_browser_handle", "This browser handle named a project browser, which no longer exists")
        principal = actor.principal.id
        if self.access.native_target(principal, handle) is None and (
                row is None or json.loads(row["binding_json"]).get("principal_id") != principal):
            raise DomainError("forbidden", "Browser handle is unavailable for this caller")
        return self.access.worker(actor, action, {key: value for key, value in body.items() if key != "handle"}, handle=handle)
