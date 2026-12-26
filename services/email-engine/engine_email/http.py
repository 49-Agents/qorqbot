import asyncio
import hmac
import json
import logging
from contextlib import asynccontextmanager, suppress
from functools import partial

import anyio
from pydantic import ValidationError
from starlette.applications import Starlette
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from . import routes as managed_routes
from .account import AccountAction, AccountMailService
from .accounts import ACCOUNT_RECORD, AccountError, Accounts
from .arrivals import Arrivals
from .fastmail import ProviderError
from .mailbox_settings import MailboxUpdate, configure, revisions
from .models import MAX_HTTP_BYTES, HandoffRequest, HistoryEvent, IntentSubmission, Outgoing, compact, digest_of
from .project import ATTACHMENT_PAGE_BYTES, ProjectMailService, parse_owned_ids
from .service import IntentCancelled, IntentConflict
from .store import HandoffTargetForbidden, HandoffTargetNotFound, Store

LOG = logging.getLogger(__name__)
ADMIN_BYTES = 65536
SETUP_ERRORS = {"project_folder_missing_or_not_dedicated", "private_history_folder_missing_or_not_dedicated",
    "sender_outside_project", "fastmail_sender_identity_missing_or_ambiguous",
    "fastmail_identity_remove_auto_bcc_and_reply_to"}


class TooLarge(Exception):
    pass


def fail(code, status=400, **details):
    return JSONResponse({"error": code, **details}, status_code=status)


def provider_failure(exc):
    return fail(exc.code, exc.status or 502)


def invalid_fields(code, exc):
    return fail(code, fields=[".".join(map(str, item["loc"])) for item in exc.errors()])


def body(request, limit):
    """The request body, for a handler in its worker thread; the event loop reads it and stops at the limit."""
    async def receive():
        content = bytearray()
        async for chunk in request.stream():
            content += chunk
            if len(content) > limit:
                raise TooLarge
        return bytes(content)
    return anyio.from_thread.run(receive)


def attachment_response(content, **headers):
    return Response(content, media_type="application/octet-stream",
        headers={"X-Content-Type-Options": "nosniff", "Cache-Control": "no-store", **headers})


def attachment_page(query, load):
    offset, limit = int(query.get("offset", "0")), int(query.get("limit", ATTACHMENT_PAGE_BYTES))
    if offset < 0 or not 1 <= limit <= ATTACHMENT_PAGE_BYTES:
        raise ValueError("Invalid attachment range")
    content = load()
    if offset > len(content):
        raise ValueError("Invalid attachment offset")
    return attachment_response(content[offset:offset + limit],
        **{"X-Attachment-Total": str(len(content)), "X-Attachment-Offset": str(offset)})


def list_page(query, maximum):
    after, limit = int(query.get("after", "0")), int(query.get("limit", "100"))
    if not 0 <= after < 2**62 or not 1 <= limit <= maximum:
        raise ValueError("Invalid page")
    return after, limit


def account_mail(request, account, provider):
    query = request.query_params
    match [request.method, *request.path_params.get("path", "").strip("/").split("/")]:
        case ["GET", "" | "metadata"]:
            return account.metadata()
        case ["GET", "folders"]:
            return account.folders()
        case ["GET", "identities"]:
            return {"identities": provider.account_identities()}
        case ["GET", "messages"]:
            return account.search(dict(query))
        case ["GET", "messages", identity]:
            return account.message(identity, body=query.get("body") != "false")
        case ["GET", "messages", identity, "attachments"]:
            return {"attachments": provider.account_raw(identity, metadata=True).get("attachments", [])}
        case ["GET", "threads", _, *_] as parts:
            limit, position = int(query.get("limit", "50")), int(query.get("position", "0"))
            if not 1 <= limit <= 100 or position < 0:
                raise ValueError("Invalid page")
            return provider.account_thread("/".join(parts[2:]), limit=limit, position=position)
        case ["GET", "actions", _, *_] as parts:
            return account.receipt("/".join(parts[2:])) or fail("operation_not_found", 404)
        case ["GET", "attachments", blob_id] if query.get("message_id"):
            return attachment_page(query, lambda: account.attachment(query["message_id"], blob_id))
        case ["POST", "actions"]:
            parsed = json.loads(body(request, MAX_HTTP_BYTES))
            if not isinstance(parsed, dict):
                raise ValueError("Account action must be a JSON object")
            action = AccountAction.model_validate(parsed)
            receipt = account.apply(action, request_digest=digest_of(compact(parsed, ensure_ascii=False, allow_nan=False)))
            return JSONResponse(receipt, 200 if receipt["state"] in {"completed", "failed", "uncertain"} else 202)
    return fail("not_found", 404)


def create_app(service, *, background=True, settings=None, store=None, accounts=None, arrivals=None,
        gmail_factory=None, fastmail_factory=None):
    """Without a Fastmail credential service is None: settings and store are required then, and only the routes of the
    registered accounts and of the arrivals do any work."""
    settings = settings or service.settings
    store = store or service.store
    account = project = None
    if service is not None:
        account = AccountMailService(settings, store, service.provider, account_key=store.bound_account_id)
        project = ProjectMailService(settings, service.provider)
    if accounts is None:
        accounts = Accounts(settings, store, fastmail=(service.provider, account) if service is not None else None,
            gmail_factory=gmail_factory, fastmail_factory=fastmail_factory)
    if arrivals is None:
        arrivals = Arrivals(store, accounts)
    routes = []

    async def repeat(seconds, failure, *operations):
        while True:
            for operation in operations:
                try:
                    await anyio.to_thread.run_sync(operation)
                except Exception:
                    LOG.error(failure)
            await asyncio.sleep(seconds)

    @asynccontextmanager
    async def lifespan(app):
        tasks = []
        if background:
            tasks.append(asyncio.create_task(repeat(settings.arrival_seconds,
                "New-mail pass failed; arrivals are not current", arrivals.run_once)))
            if service is not None:
                tasks.append(asyncio.create_task(repeat(settings.sync_seconds,
                    "Email background pass failed; mailbox state is not current", service.sync, service.collect_history,
                    service.collect_outlook, partial(service.reconcile_pending, scheduled=True))))
        try:
            yield
        finally:
            for task in tasks:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
            try:
                if service is not None:
                    service.close()
            finally:
                accounts.close()

    def client_of(request):
        scheme, _, secret = request.headers.get("Authorization", "").partition("Bearer ")
        return settings.integration_client(secret) if secret and not scheme and "token" not in request.query_params else None

    def holds(request, kind):
        if kind == "client":
            return client_of(request) is not None
        token = {"read": settings.read_token, "send": settings.send_token, "admin": settings.admin_token}[kind]
        return bool(token) and "token" not in request.query_params and hmac.compare_digest(
            request.headers.get("Authorization", "").encode(), f"Bearer {token}".encode())

    def route(path, kinds, method="GET", project_mail=True):
        """Registers a handler that runs in a worker thread, for callers who hold one of the kinds of token."""
        def register(handler):
            async def endpoint(request):
                if not any(holds(request, kind) for kind in kinds.split()):
                    return fail("unauthenticated", 401)
                if project_mail and service is None:
                    return fail("fastmail_not_configured", 409)
                try:
                    result = await anyio.to_thread.run_sync(handler, request)
                except TooLarge:
                    return fail("request_too_large", 413)
                return result if isinstance(result, Response) else JSONResponse(result)
            routes.append(Route(path, endpoint, methods=method.split()))
            return handler
        return register

    async def health(request):
        return JSONResponse({"live": True, "service": "engine-email", "provider": "fastmail"})

    routes.append(Route("/health/live", health))

    # Project mailboxes

    @route("/mailboxes/configure", "admin", "POST")
    def configure_mailbox(request):
        content = body(request, ADMIN_BYTES)
        try:
            result = configure(service, MailboxUpdate.model_validate_json(content))
        except ValidationError:
            return fail("invalid_mailbox")
        except ValueError as exc:
            return fail("mailbox_configuration_conflict", 409, message=str(exc))
        except ProviderError as exc:
            return fail(exc.code, 400 if exc.code in SETUP_ERRORS else 502)
        refresh_views()
        return result

    def refresh_views():
        project.settings = account.settings = service.settings

    def mailbox_view(kind, handler, kinds="read", provider_error=provider_failure):
        def view(request):
            try:
                return handler(request, service.settings.mailbox(request.path_params["mailbox"]))
            except ValueError:
                return fail("invalid_request")
            except ProviderError as exc:
                return provider_error(exc)
        route("/mailboxes/{mailbox}/" + kind, kinds)(view)

    @route("/mailboxes", "read")
    def mailboxes(request):
        try:
            return {"mailboxes": [box.model_dump() for box in service.settings.mailboxes],
                "mailbox_revisions": revisions(service.store), "shared_senders": service.shared_sender_metadata(),
                "sync": service.store.sync_status()}
        except ValueError:
            return fail("invalid_request")
        except ProviderError as exc:
            return upstream_failure(exc)

    def upstream_failure(exc):
        return fail(exc.code, 502, provider_status=exc.status)

    def saved_send(request, mailbox):
        row = service.store.send(request.query_params.get("request_id", ""))
        if row is None or (row["mailbox"], row["project_id"]) != (mailbox.ref, mailbox.project_id):
            return fail("send_not_found", 404)
        return Store.receipt(row)

    def cached_message(request, mailbox):
        parse_owned_ids(request.query_params.get("owned_ids"))
        message = service.store.message(mailbox.ref, request.query_params.get("message_id", ""))
        return {"message": message} if message else fail("message_not_found", 404)

    def message_files(request, mailbox, single):
        """Files of a cached message; with owned_ids or a range they come from the project's view of the provider."""
        query = request.query_params
        identity, attachment_id = query.get("message_id", ""), query.get("attachment_id", "")
        owned = parse_owned_ids(query.get("owned_ids"))
        if owned or single and ("offset" in query or "limit" in query):
            try:
                if single:
                    return attachment_page(query, lambda: project.attachment(mailbox, identity, attachment_id, owned))
                return {"attachments": project.attachments(mailbox, identity, owned)}
            except ProviderError as exc:
                return provider_failure(exc)
        if service.store.message(mailbox.ref, identity) is None:
            return fail("message_not_found", 404)
        found = service.provider.attachments(mailbox, identity)
        if not single:
            return {"attachments": found}
        if not any(item["id"] == attachment_id for item in found):
            return fail("attachment_not_found", 404)
        return attachment_response(service.provider.attachment(mailbox, identity, attachment_id))

    mailbox_view("send", saved_send, provider_error=upstream_failure)
    mailbox_view("message", cached_message, provider_error=upstream_failure)
    mailbox_view("attachments", partial(message_files, single=False), provider_error=upstream_failure)
    mailbox_view("attachment", partial(message_files, single=True), provider_error=upstream_failure)
    mailbox_view("search", lambda request, mailbox: project.search(mailbox, dict(request.query_params)))
    mailbox_view("drafts", lambda request, mailbox: project.drafts(mailbox, dict(request.query_params)))

    @route("/mailboxes/{mailbox}/messages", "client read")
    def mailbox_messages(request):
        client, ref = client_of(request), request.path_params["mailbox"]
        try:
            access = managed_routes.mailbox_access(service, client, ref) if client else "full"
            if access is None:
                return fail("mailbox_not_allowed_for_client", 403)
            mailbox = service.settings.mailbox(ref)
            after, limit = list_page(request.query_params, 500)
            return service.store.messages(mailbox.ref, after=after, limit=limit, exclude_sent_copies=client is not None,
                correlated_owner=client.workflow_owner if access == "correlated" else None)
        except ValueError:
            return fail("invalid_request")

    @route("/mailboxes/{mailbox}/send/cancel", "read", "POST")
    def cancel(request):
        content = body(request, 1024)
        try:
            data = json.loads(content)
            if not isinstance(data, dict) or set(data) != {"request_id"} or not isinstance(data["request_id"], str):
                raise ValueError("Invalid cancellation")
            return service.cancel(service.settings.mailbox(request.path_params["mailbox"]), data["request_id"])
        except ValueError:
            return fail("invalid_cancellation")

    @route("/sync", "read", "POST")
    def sync(request):
        return service.sync()

    @route("/sends", "send", "POST")
    def submit(request):
        content = body(request, MAX_HTTP_BYTES)
        try:
            receipt = service.submit(Outgoing.model_validate_json(content))
        except ValidationError as exc:
            return invalid_fields("invalid_message", exc)
        except ValueError:
            return fail("invalid_or_conflicting_send", 409)
        return JSONResponse(receipt, 200 if receipt["state"] in {"sent", "failed", "canceled"} else 202)

    @route("/sends/{request_id}", "send")
    def send_receipt(request):
        row = service.store.send(request.path_params["request_id"])
        return Store.receipt(row) if row else fail("send_not_found", 404)

    @route("/history/events", "read", "POST")
    def append_history(request):
        if service.history is None:
            return fail("history_unavailable", 503)
        content = body(request, MAX_HTTP_BYTES)
        try:
            event = HistoryEvent.model_validate_json(content)
        except ValueError:
            return fail("invalid_history_event")
        try:
            return service.history.append(event.event_id, event.kind, event.content)
        except ValueError:
            return fail("history_event_conflict", 409)

    # Accounts and arrivals

    def serve_account(request, account, provider, entry=None):
        try:
            return account_mail(request, account, provider)
        except ValidationError:
            return fail("invalid_account_action")
        except ValueError:
            return fail("invalid_account_request")
        except ProviderError as exc:
            if entry is not None:
                entry.observe(exc)
            return provider_failure(exc)

    @route("/fastmail", "admin")
    @route("/fastmail/{path:path}", "admin", "GET POST")
    def fastmail_account(request):
        return serve_account(request, account, service.provider)

    @route("/accounts", "admin", project_mail=False)
    def account_list(request):
        return {"accounts": accounts.listing()}

    @route("/accounts/{account_id}/{path:path}", "admin", "GET POST", project_mail=False)
    def account_surface(request):
        entry = accounts.get(request.path_params["account_id"])
        if entry is None:
            return fail("account_not_found", 404)
        result = serve_account(request, entry.service, entry.provider, entry)
        if not isinstance(result, Response) or result.status_code < 400:
            entry.observe()
        return result

    @route("/accounts/{account_id}", "admin", "GET PUT DELETE", project_mail=False)
    def account_item(request):
        account_id = request.path_params["account_id"]
        if request.method == "GET":
            return account_surface(request)
        try:
            if request.method == "DELETE":
                return {"removed": accounts.remove(account_id)}
            record = ACCOUNT_RECORD.validate_json(body(request, ADMIN_BYTES))
            entry, _ = accounts.put(account_id, record)
            arrivals.baseline(entry)
            return entry.public()
        except ValidationError:
            return fail("invalid_account")  # Nothing more: the details could repeat a credential.
        except AccountError as exc:
            return fail(exc.code, exc.status)

    @route("/arrivals", "admin", project_mail=False)
    def arrivals_read(request):
        try:
            after, limit = list_page(request.query_params, 200)
        except ValueError:
            return fail("invalid_request")
        return store.arrivals_after(after, limit)

    # Integration clients

    @route("/integrations/intents", "client", "POST")
    def submit_intent(request):
        content = body(request, MAX_HTTP_BYTES)
        try:
            submission = IntentSubmission.model_validate_json(content)
        except ValidationError as exc:
            return invalid_fields("invalid_intent", exc)
        try:
            receipt = service.submit_intent(client_of(request), submission)
        except IntentCancelled:
            return fail("intent_cancelled", 409, intent_id=submission.intent_id)
        except IntentConflict:
            return fail("intent_conflict", 409)
        except ValidationError as exc:
            return invalid_fields("invalid_message", exc)
        except ValueError as exc:
            return fail("invalid_intent_request", message=str(exc))
        return JSONResponse(receipt, 200 if receipt["state"] in {"confirmed", "failed", "cancelled", "uncertain"} else 202)

    @route("/integrations/intents/{intent_id}", "client")
    def read_intent(request):
        return service.intent(client_of(request), request.path_params["intent_id"]) or fail("intent_not_found", 404)

    @route("/integrations/intents/{intent_id}/cancel", "client", "POST")
    def cancel_intent(request):
        return service.cancel_intent(client_of(request), request.path_params["intent_id"])

    @route("/integrations/threads/{thread_or_message_id}/handoff", "client", "POST")
    def handoff(request):
        content = body(request, ADMIN_BYTES)
        try:
            wanted = HandoffRequest.model_validate_json(content)
        except ValidationError:
            return fail("invalid_handoff")
        try:
            return service.handoff(client_of(request), request.path_params["thread_or_message_id"], wanted)
        except IntentConflict:
            return fail("handoff_conflict", 409)
        except HandoffTargetNotFound as exc:
            return fail("handoff_target_not_found", 404, message=str(exc))
        except HandoffTargetForbidden as exc:
            return fail("handoff_target_forbidden", 403, message=str(exc))
        except ValueError as exc:
            return fail("invalid_handoff_request", message=str(exc))

    @route("/integrations/routes/{action}", "admin", "POST")
    def change_route(request):
        model, change = {"ensure": (managed_routes.RouteEnsure, managed_routes.ensure),
            "deactivate": (managed_routes.RouteDeactivate, managed_routes.deactivate)}.get(
            request.path_params["action"], (None, None))
        if model is None:
            return fail("not_found", 404)
        try:
            result = change(service, model.model_validate_json(body(request, ADMIN_BYTES)))
        except managed_routes.RouteConflict as exc:
            return fail(exc.code, 409, message=str(exc))
        except managed_routes.RouteRejected as exc:
            return fail(exc.code, message=str(exc))
        except (ValueError, TooLarge):
            return fail("invalid_route_request")
        refresh_views()
        return result

    @route("/integrations/routes", "admin")
    @route("/integrations/routes/{project_id}", "admin")
    def route_status(request):
        client_id, project_id = request.query_params.get("client_id", ""), request.path_params.get("project_id")
        try:
            managed_routes.client_for(service, client_id)
        except managed_routes.RouteRejected as exc:
            return fail(exc.code, 404)
        if project_id is None:
            return managed_routes.listing(service, client_id)
        row = managed_routes.route(service.store, client_id, project_id)
        return managed_routes.view(service, row) if row else fail("route_not_found", 404)

    return Starlette(routes=routes, lifespan=lifespan)
