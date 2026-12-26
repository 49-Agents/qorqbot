import secrets

from pydantic import Field

from .account import AccountAction, AccountMailService
from .fastmail import ProviderError
from .mailbox_settings import register
from .models import Mailbox, Name60, Name100, Name120, Strict, digest_of
from .store import find, insert, now

REVOKED_REASON = "integration_route_revoked"
ARCHIVE = "outreach_archive"


class RouteError(ValueError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


class RouteRejected(RouteError):
    pass


class RouteConflict(RouteError):
    pass


class RouteEnsure(Strict):
    request_id: Name120
    client_id: Name60
    project_id: Name120
    sender_ref: Name100
    generation: int = Field(ge=1, le=2**53)
    active: bool = True
    mailbox_ref: Name100 | None = None


class RouteDeactivate(Strict):
    request_id: Name120
    client_id: Name60
    project_id: Name120
    generation: int = Field(ge=1, le=2**53)


def _key(client_id, project_id):
    return digest_of(f"{client_id}:{project_id}")[:32]


def route_id(client_id, project_id):
    return "route-" + _key(client_id, project_id)


def archive_ref(client_id, project_id):
    return "oa-" + _key(client_id, project_id)


def _by_ref(items, ref):
    return next((item for item in items if item.ref == ref), None)


def routes_for(store, client_id):
    with store.connect() as db:
        return [dict(row) for row in
            db.execute("SELECT * FROM outreach_routes WHERE client_id=? ORDER BY project_id", (client_id,))]


def route(store, client_id, project_id):
    with store.connect() as db:
        return find(db, "outreach_routes", client_id=client_id, project_id=project_id)


def _save(store, row, **changes):
    """Saves the changes and returns the new row; the revision moves only when a value does."""
    changes = {key: value for key, value in changes.items() if row[key] != value}
    if not changes:
        return row
    changes.update(revision=row["revision"] + 1, updated_at=now())
    with store.write_transaction() as db:
        db.execute(f"UPDATE outreach_routes SET {','.join(key + '=?' for key in changes)} WHERE route_id=?",
            (*changes.values(), row["route_id"]))
    return {**row, **changes}


def view(service, row, *, request_id=None, operation=None):
    sender = _by_ref(service.settings.shared_senders, row["sender_ref"])
    bound = row["state"] == "ready" and bool(row["active"])
    usable = bool(sender and sender.enabled and sender.permits_project(row["project_id"]))
    result = {**{key: row[key] for key in ("route_id", "revision", "generation", "client_id", "project_id", "mailbox_ref",
        "purpose", "sender_ref")}, "active": bool(row["active"]), "state": row["state"], "ready": bound and usable,
        "blocker": "sender_unavailable" if bound and not usable else row["blocker"], "updated_at": row["updated_at"]}
    # Health is shown beside the route and never changes it: a browser crash must not revoke approvals.
    health = service.sender_health(sender) if sender else None
    if health is not None:
        result.update(sender_health=health, send_available=result["ready"] and health["status"] == "healthy")
    if request_id is not None:
        result["receipt"] = {"request_id": request_id, **({"folder_operation": operation} if operation else {})}
    return result


def _begin(service, request, original):
    """Records the request, known by the digest of the original one, and the wanted route; returns the row."""
    digest = digest_of(original.model_dump_json())
    active, wanted = getattr(request, "active", False), {key: value for key in ("sender_ref", "mailbox_ref")
        if (value := getattr(request, key, None))}
    with service.store.write_transaction() as db:
        receipt = find(db, "outreach_route_requests", request_id=request.request_id)
        if receipt and (receipt["client_id"], receipt["digest"]) != (request.client_id, digest):
            raise RouteConflict("route_request_conflict", "Route request ID was already used for another change")
        row = find(db, "outreach_routes", client_id=request.client_id, project_id=request.project_id)
        if row:
            rebound = {key for key, value in wanted.items() if row[key] not in {None, value}}
            if not receipt and request.generation < row["generation"]:
                raise RouteConflict("stale_generation", "A newer route generation was already recorded")
            if not receipt and request.generation == row["generation"] and (rebound or bool(row["active"]) != active):
                raise RouteConflict("stale_generation", "This generation already recorded a different route")
            if "sender_ref" in rebound:
                raise RouteConflict("route_sender_immutable", "A route's shared sender cannot be reassigned")
            if rebound:
                raise RouteConflict("route_mailbox_immutable", "A route's mailbox cannot be reassigned")
        if not receipt:
            db.execute("INSERT INTO outreach_route_requests VALUES(?,?,?,'{}')", (request.request_id, request.client_id, digest))
        if not row:
            stamp = now()
            insert(db, "outreach_routes", {"route_id": route_id(request.client_id, request.project_id),
                "client_id": request.client_id, "project_id": request.project_id, **wanted, "active": int(active),
                "generation": request.generation, "state": "provisioning" if active else "disabled", "revision": 1,
                "created_at": stamp, "updated_at": stamp})
            return find(db, "outreach_routes", client_id=request.client_id, project_id=request.project_id)
    if request.generation < row["generation"]:
        return row  # The repeat of a request that a newer one has replaced.
    if not active:
        wanted.update(state="disabled", blocker=None)
    elif row["state"] == "disabled":
        wanted.update(state="provisioning", blocker=None)
    return _save(service.store, row, generation=request.generation, active=int(active), **wanted)


def client_for(service, client_id):
    for client in service.settings.integrations:
        if client.client_id == client_id:
            return client
    raise RouteRejected("unknown_client", "Integration client is not configured")


def ensure(service, request):
    client = client_for(service, request.client_id)
    if not client.managed_routes:
        raise RouteRejected("managed_routes_disabled", "Managed routes are not enabled for this client")
    if client.project_ids and request.project_id not in client.project_ids:
        raise RouteRejected("client_project_restricted", "The client's static project scope excludes this project")
    if not request.active:
        return deactivate(service, RouteDeactivate(**request.model_dump(
            include={"request_id", "client_id", "project_id", "generation"})), digest_source=request)
    sender = _by_ref(service.settings.shared_senders, request.sender_ref)
    if sender is None or not sender.permits_project(request.project_id):
        raise RouteRejected("sender_outside_project", "The shared sender does not grant this project")
    with service.send_lock, service.sync_lock:
        row, operation = _begin(service, request, request), None
        if row["generation"] <= request.generation and row["active"] and row["state"] != "ready":
            row, operation = _provision(service, row)
        return view(service, row, request_id=request.request_id, operation=operation)


def _provision(service, row):
    """Binds the named mailbox, or the route's own archive folder; returns (row, folder operation)."""
    store, boxes = service.store, service.settings.mailboxes

    def fail(blocker, state="failed"):
        return _save(store, row, state=state, blocker=blocker)

    if row["mailbox_ref"] and row["purpose"] != ARCHIVE:
        box = _by_ref(boxes, row["mailbox_ref"])
        if box is None or box.project_id != row["project_id"] or box.archive_only and box.sender_ref != row["sender_ref"]:
            return fail("mailbox_outside_project"), None
        return _save(store, row, state="ready", blocker=None, purpose=box.purpose), None
    ref = archive_ref(row["client_id"], row["project_id"])
    if box := _by_ref(boxes, ref):
        if (box.project_id, box.sender_ref) != (row["project_id"], row["sender_ref"]):
            return fail("mailbox_outside_project"), None
        return _save(store, row, state="ready", blocker=None, mailbox_ref=ref, purpose=ARCHIVE, folder_id=box.folder_id), None
    if not row["folder_name"]:
        # Saved before the folder is created: only this route's own create can carry the random part.
        row = _save(store, row, folder_name=f"Outreach archive {row['project_id']} {secrets.token_hex(6)}",
            mailbox_ref=ref, purpose=ARCHIVE)
    operation = None
    try:
        if not row["folder_id"]:
            folders = _named_folders(service, row)
            if len(folders) > 1:
                return fail("archive_folder_ambiguous"), None
            if not folders:
                attempt = row["folder_attempts"] + 1
                row = _save(store, row, folder_attempts=attempt)
                request_id = f"{row['route_id']}-folder-{attempt}"
                receipt = AccountMailService(service.settings, store, service.provider).apply(AccountAction(
                    request_id=request_id, account_id=service.provider.account_id, action="folder_create",
                    name=row["folder_name"]))
                operation = {"request_id": request_id, "state": receipt["state"]}
                if receipt["state"] == "uncertain":
                    return fail("archive_folder_uncertain", "uncertain"), operation
                created = (receipt["result"].get("folder") or {}).get("id")
                # A refused name can mean that an earlier uncertain create went through.
                folders = [created] if receipt["state"] == "completed" and created else _named_folders(service, row)
                if len(folders) != 1:
                    return fail("archive_folder_unavailable"), operation
            row = _save(store, row, folder_id=folders[0])
    except ProviderError as exc:
        state = "uncertain" if exc.uncertain else "failed"
        return fail("archive_folder_" + ("uncertain" if exc.uncertain else "unavailable"), state), None
    with store.connect() as db:
        managed = find(db, "managed_mailboxes", ref=ref)
    try:
        register(service, Mailbox(ref=ref, folder_id=row["folder_id"], project_id=row["project_id"], purpose=ARCHIVE,
            sender_ref=row["sender_ref"]), managed["revision"] if managed else 0)
    except (ValueError, ProviderError):
        return fail("archive_folder_invalid"), operation
    return _save(store, row, state="ready", blocker=None), operation


def _named_folders(service, row):
    return [item["id"] for item in service.provider.account_folders()
        if item.get("name") == row["folder_name"] and not item.get("parentId")]


def deactivate(service, request, *, digest_source=None):
    client_for(service, request.client_id)
    store = service.store
    with service.send_lock, service.sync_lock:
        row = _begin(service, request, digest_source or request)
        cancelled = 0
        if not row["active"] and row["mailbox_ref"]:
            with store.connect() as db:
                queued = db.execute("""SELECT i.request_id FROM integration_intents i JOIN sends s ON s.request_id=i.request_id
                    WHERE i.client_id=? AND i.project_id=? AND i.mailbox=? AND s.state='queued'
                    AND json_extract(s.payload,'$.sender_ref')=?""", (request.client_id, request.project_id,
                    row["mailbox_ref"], row["sender_ref"])).fetchall()
            for (request_id,) in queued:
                cancelled += store.cancel_send_if_queued(request_id, reason=REVOKED_REASON)["state"] == "canceled"
            store.flush_history()
        return {**view(service, row, request_id=request.request_id), "cancelled_queued": cancelled}


def submit_permitted(service, client, mailbox_ref, project_id, sender_ref):
    if client.project_ids and project_id not in client.project_ids:
        return False
    row = route(service.store, client.client_id, project_id)
    if row and sender_ref is not None and (row["mailbox_ref"], row["sender_ref"]) == (mailbox_ref, sender_ref):
        # The route decides even where a static grant names the same mailbox, so that a shutdown always holds.
        return bool(client.managed_routes and row["active"] and row["state"] == "ready")
    return mailbox_ref in client.allowed_mailboxes


def mailbox_access(service, client, mailbox_ref):
    """'full', 'correlated' (a revoked route: only replies to the client's own mail) or None."""
    if mailbox_ref in client.allowed_mailboxes:
        return "full"
    rows = routes_for(service.store, client.client_id) if client.managed_routes else []
    rows = [row for row in rows if row["mailbox_ref"] == mailbox_ref]
    if not rows:
        return None
    return "full" if any(row["active"] and row["state"] == "ready" for row in rows) else "correlated"


def handoff_scope(service, client):
    """The mailboxes and projects a handoff may name; revoked routes count too. No projects means no limit."""
    rows = routes_for(service.store, client.client_id) if client.managed_routes else []
    mailboxes = [*client.allowed_mailboxes, *(row["mailbox_ref"] for row in rows if row["mailbox_ref"])]
    projects = [*client.project_ids, *(row["project_id"] for row in rows)] if client.project_ids else []
    return list(dict.fromkeys(mailboxes)), list(dict.fromkeys(projects))


def listing(service, client_id):
    return {"routes": [view(service, row) for row in routes_for(service.store, client_id)]}
