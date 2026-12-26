import base64
from contextlib import nullcontext
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from email import policy
from email.parser import BytesParser
import json
from pathlib import PurePosixPath

from markdown_it import MarkdownIt
from starlette.responses import JSONResponse, Response

from qorqut.composition.locations import project_root
from qorqut.owner_work import owner_projects
from qorqut_operations.contracts import DomainError, InvocationOptions, canonical_hash, new_id, plain
from qorqut_operations.storage.repositories import decode_row
from qorqut_operations.team_channel import is_installation_owner

from .http import NO_STORE, check_body_length, checked_fields, forbidden, invalid, not_found, read_json, revalidated
from .mcp import in_worker
from .results import response
from .routine_views import hourly_runs, recent_runs, run_view

OPTIONS = {"expected_revision", "idempotency_key", "supersedes_signoff_id", "expected_superseded_status_revision"}
UPLOADS = {"context_upload", "context_dump"}
# What a page of notes or Context reads: its filing state comes from the Context queue and the jobs.
DOCUMENT_KINDS = {"documents", "jobs_routines", "context_queue"}
# By document kind; every other kind is shown as a note.
ITEM_KINDS = {"context_topic": "topic", "context_person": "person", "context_upload": "inbox", "context_dump": "dump",
              "context_map": "map", "pillar": "pillar", "context": "pillar"}
INLINE_MEDIA = set("image/png image/jpeg image/gif image/webp image/avif video/mp4 video/webm audio/mpeg audio/ogg".split())
PROGRAM_FIELDS = {"id", "version", "input_schema", "scope_kinds", "timeout_seconds", "unavailable_reason"}
GLOBAL_ROUTINES = "manage_global_routines"
NO_BACKGROUND = "Background service is not attached"
UNKNOWN_ENDPOINT = "Endpoint is not registered"


def integer_parameter(value, name, minimum, maximum):
    try:
        number = int(value)
    except (ValueError, TypeError):
        raise invalid(f"{name} must be an integer") from None
    if isinstance(value, bool) or not minimum <= number <= maximum:
        raise invalid(f"{name} must be {minimum}-{maximum}")
    return number


def project_task_page(tasks, query, project_id):
    """One page of the task views, open tasks and early due dates first; the search reads titles, tags and notes."""
    from qorqut_operations.application.plans import page
    search, visibility = query.get("search", "").strip().lower(), query.get("visibility", "active")
    if visibility not in ("active", "snoozed", "all"):
        raise invalid("Unknown task visibility")
    # The cursor is bound to these arguments and to the values of ``position``.
    arguments = {"search": search, "visibility": visibility,
                 "limit": integer_parameter(query.get("limit", "50"), "limit", 1, 100)}
    if query.get("cursor"):
        arguments["cursor"] = query["cursor"]
    now = datetime.now(timezone.utc)

    def closed(task):
        return task.get("status") in ("done", "cancelled")

    def found(texts):
        return any(search in str(text).lower() for text in texts)

    def shown(task):
        if search and not (search in task["title"].lower() or found(task.get("tags", []))
                           or found(note.get("text", "") for note in task.get("notes", []))):
            return False
        if visibility == "all":
            return True
        if closed(task):
            return False
        until = task.get("snoozed_until")
        snoozed = bool(until) and datetime.fromisoformat(until.replace("Z", "+00:00")) > now
        return snoozed == (visibility == "snoozed")

    def position(task):
        return int(closed(task)), task.get("due") or "9999", task["title"], task["id"]

    selected, cursor = page(list(filter(shown, tasks)), arguments, project_id, "dashboard_tasks", reverse=False, key=position)
    return {"tasks": selected, "next_cursor": cursor}


def _member_label(member):
    return member["kind"] + ":" + (member.get("name") or member["display_name"])


def _by_id(rows):
    return {row["id"]: row for row in rows}


def _stem(path):
    return PurePosixPath(path).stem


def _excerpt(text):
    return " ".join(text.split())[:200]


def _pinned(meta):
    return meta.get("pinned") in (True, "true")


def _global(context):
    return replace(context, project_id=None, review_project_id=None)


def _manages_global(context):
    return GLOBAL_ROUTINES in context.global_capabilities


def _json(data):
    return JSONResponse(data, headers=NO_STORE)


def _done(result, shape, status=200):
    """``shape`` makes the body of a finished change from its data; any other result is answered as it is."""
    return JSONResponse(shape(plain(result.data)), status) if result.status == "ok" else response(result)


def _ok(data):
    return {"ok": True, **data}


# These take the dashboard as an argument: its public methods also run on a stand-in that has no private ones.

async def _answer(dashboard, context, operation, *arguments):
    return await in_worker(lambda: response(dashboard.invoke(context, operation, *arguments)))


def _watched(dashboard, request, context, kinds, produce):
    return revalidated(request, dashboard.runtime.changes, kinds, context.project_id, produce)


def _slots(dashboard, context, cron, zone):
    return dashboard.data(context, "schedules_preview", {"when": {"kind": "cron", "cron": cron, "timezone": zone}})["slots"]


def _task_views(dashboard, context, tasks):
    members = _by_id(dashboard.assignees(context)) if tasks else {}
    return [dashboard.task_view(context, task, members=members) for task in tasks]


def _note_views(dashboard, context, rows):
    with dashboard.runtime.database.read() as uow:
        uploads = dashboard.journal_uploads(rows, uow)
        return [dashboard.page_view(row, uow, context, journal_uploads=uploads.get(row["id"], ())) for row in rows]


def _routine_names(uow):
    """The ``projects`` and ``definitions`` of ``recent_runs``."""
    slugs = {row["id"]: row["slug"] for row in uow.connection.execute("SELECT id,slug FROM projects")}
    rows = uow.connection.execute("SELECT r.namespace,r.id,r.name,json_extract(s.when_json,'$.timezone') AS timezone "
                                  "FROM routines r LEFT JOIN schedules s ON s.id=r.id")
    return slugs, {(row["namespace"], row["id"]): {"name": row["name"], "timezone": row["timezone"]} for row in rows}


def _my_tasks(dashboard, context):
    if context.principal_kind != "human":
        raise forbidden("Personal tasks require a human principal")
    with dashboard.runtime.database.read() as uow:
        rows = uow.connection.execute("SELECT id,slug,name FROM projects WHERE archived_at IS NULL ORDER BY slug")
        projects = [dict(row) for row in rows if row["id"] in context.allowed_project_ids]
    found = []
    for project in projects:
        selected = context.select_project(project["id"])
        mine = {"assignee_id": context.principal_id, "include_closed": True, "snooze_filter": "all"}
        tasks = dashboard.collection(selected, "tasks_list", mine, key="tasks")
        found += [{**view, "project": project} for view in _task_views(dashboard, selected, tasks)]
    return {"principal_id": context.principal_id, "tasks": found}


def _projects(dashboard, context):
    with dashboard.runtime.database.read() as uow:
        rows = owner_projects(uow, context.principal_id)
    views = []
    for identity, row in rows.items():
        config, parent = json.loads(row["config_json"]), row["parent_id"]
        views.append({
            "slug": row["slug"], "path": str(project_root(dashboard.runtime.paths, row)), "name": row["name"], "id": identity,
            "project_id": identity, "parent_id": parent if parent in rows else None,
            "one_liner": config.get("one_liner", config.get("description", "")), "website": config.get("website"),
            "owner": context.principal.display_name})
    return views


def _marketplace(dashboard, context):
    kinds = []
    if context.allowed_project_ids:
        selected = context.select_project(min(context.allowed_project_ids))
        for reference in dashboard.data(selected, "roles_list")["roles"]:
            role = dashboard.data(selected, "roles_get", {"role": reference})["role"]
            manifest = role["manifest"]
            if "project" in manifest["scope_kinds"]:
                kinds.append({"id": reference["id"], "role": reference, "label": manifest.get("name", reference["id"]),
                              "description": role["brief"], "available": True, **dashboard.appearance({"role": reference})})
    return {"v": 2, "kinds": kinds}


GLOBAL_READS = {("me", "tasks"): _my_tasks, ("project",): _projects, ("marketplace",): _marketplace,
                ("sessions",): lambda dashboard, context: []}


def _global_read(dashboard, request, context, parts):
    read = GLOBAL_READS.get(tuple(parts)) if request.method == "GET" else None
    if read is None:
        raise not_found(UNKNOWN_ENDPOINT)
    return JSONResponse(read(dashboard, context))


def _tasks(dashboard, request, context):
    query = request.query_params
    paged = query.get("paged") == "1"

    def produce():
        closed = bool(query.get("all") or query.get("closed"))
        tasks = dashboard.collection(context, "tasks_list", {
            "include_closed": closed, "snooze_filter": query.get("snooze_filter", "all" if closed else "active")}, key="tasks")
        views = _task_views(dashboard, context, [task for task in tasks if not query.get("closed") or task["closed"]])
        return _json(project_task_page(views, query, context.project_id)) if paged else JSONResponse(views)

    # A snooze ends without any write, so no version vouches for a page.
    return produce() if paged else _watched(dashboard, request, context, {"tasks", "agents"}, produce)


def _log(dashboard, request, context):
    try:
        limit = int(request.query_params.get("n", "40"))
    except ValueError:
        raise invalid("Log limit must be an integer") from None

    def produce():
        rows = (dashboard.data(context, "actions_list", {"limit": limit})["actions"] if limit
                else dashboard.collection(context, "actions_list", key="actions"))
        return JSONResponse([dashboard.log_view(row) for row in rows])
    return _watched(dashboard, request, context, {"action_logs"}, produce)


def _live(dashboard, request, context):
    def produce():
        platform, since = dashboard.live_platform_signoffs(context, request.query_params.get("since") or None)
        signoffs = dashboard.data(context, "signoffs_list", {"limit": 1})
        learnings = dashboard.data(context, "learnings_list", {"state": "open", "limit": 1})
        return JSONResponse({
            "platform_signoffs": platform, "since": since, "learnings_open": learnings["counts"]["open"],
            "routine_failures": dashboard.live_routine_failures(context, datetime.now(timezone.utc)),
            "signoffs_pending": signoffs["counts"]["pending"]})
    return _watched(dashboard, request, context, {"signoffs", "learnings", "jobs_routines"}, produce)


def _learnings(dashboard, request, context):
    def produce():
        from qorqut.domains.learnings.shared import STATES
        items = dashboard.collection(context, "learnings_list")
        counts = {state: sum(row["state"] == state for row in items) for state in STATES}
        return JSONResponse({"items": items, "counts": counts})
    return _watched(dashboard, request, context, {"learnings"}, produce)


def _change_learning(dashboard, context, learning_id, action, body):
    revision = dashboard.data(context, "learnings_get", {"learning_id": learning_id})["item"]["revision"]
    arguments = {"learning_id": learning_id}
    if action == "keep-both":
        checked_fields(body, OPTIONS)
        operation = "learnings_keep_both"
    elif action == "state":
        checked_fields(body, {"state", "note"} | OPTIONS, {"state"})
        operation = "learnings_review"
        arguments["state"] = body["state"]
        if "note" in body:
            arguments["feedback"] = body["note"]
    else:
        checked_fields(body, {"text", "tag", "scope", "bucket"} | OPTIONS)
        operation = "learnings_edit"
        arguments["changes"] = {key: value for key, value in body.items() if key not in OPTIONS}
    return _done(dashboard.invoke(context, operation, arguments, dashboard.options(body, revision=revision)), _ok)


def _task_fields(dashboard, context, given):
    """The task's own fields: the owners by assignee id, and an empty due date as none."""
    fields = {key: value for key, value in given.items() if key not in ("owner", "owners")}
    if len(fields) < len(given):
        owners = given.get("owners", [given["owner"]] if given.get("owner") else [])
        fields["assignee_ids"] = [dashboard.assignee_id(context, owner) for owner in owners]
    if fields.get("due") == "":
        fields["due"] = None
    return fields


def _create_task(dashboard, context, body):
    allowed = {"title", "owner", "owners", "status", "due", "tags", "note", "blocked_by", "fields", "task_type", "overview",
               "email_conversation_id", "customer_kind", "customer_state", "customer_profile", "status_line", "next_step"}
    checked_fields(body, allowed | OPTIONS, {"title"})
    given = {key: value for key, value in body.items() if key not in OPTIONS}
    arguments = _task_fields(dashboard, context, given)
    arguments.setdefault("assignee_ids", [])
    return _done(dashboard.invoke(context, "tasks_create", arguments, dashboard.options(body)),
                 lambda data: {"task": dashboard.task_view(context, data["task"])}, 201)


def _change_task(dashboard, context, task_id, action, body):
    """``action``: [] or ["done"]."""
    revision = dashboard.data(context, "tasks_get", {"task_id": task_id})["task"]["revision"]
    arguments, note = {"task_id": task_id}, {"note": body["note"]} if "note" in body else {}
    if action == ["done"]:
        checked_fields(body, {"note"} | OPTIONS)
        operation = "tasks_complete"
        arguments.update(note)
    elif action:
        raise not_found("Task endpoint is not registered")
    else:
        checked_fields(body, {"set", "note"} | OPTIONS)
        changes = _task_fields(dashboard, context, dict(body.get("set", {})))
        operation = "tasks_update" if changes else "tasks_comment"
        arguments.update({"changes": changes, **note} if changes else {"text": body.get("note", "")})
    return _done(dashboard.invoke(context, operation, arguments, dashboard.options(body, revision=revision)),
                 lambda data: {"task": dashboard.task_view(context, data["task"])})


def _notes(dashboard, request, context):
    query = request.query_params
    tag, target = query.get("tag"), dashboard.project_target(context, query.get("target_project_id"))
    rows = dashboard.collection(context, "notes_list", {**({"tag": tag} if tag else {}), **target})
    if "limit" not in query:
        return JSONResponse(_note_views(dashboard, context, rows))
    limit = integer_parameter(query["limit"], "limit", 1, dashboard.NOTE_PAGE_LIMIT)
    left = dashboard.note_page_rows(rows, dashboard.note_page_after(query.get("cursor")))
    shown = left[:limit]
    more = len(left) > limit
    return JSONResponse({"items": _note_views(dashboard, context, shown), "total": len(rows),
                         "next_cursor": dashboard.note_page_cursor(dashboard.note_page_key(shown[-1])) if more else None})


def _note(dashboard, request, context, selector):
    target = dashboard.project_target(context, request.query_params.get("target_project_id"))
    row = dashboard.document_selector(context, selector, "notes_list", arguments=target)
    return JSONResponse(_note_views(dashboard, context, [row])[0])


def _write_note(dashboard, context, tail, body):
    """``tail``: [], [note] or [note, "delete" | "upload" | "restore"]."""
    checked_fields(body, {"title", "content", "pinned", "date", "statuses", "ordubashy_visible", "expected_content_hash",
                          "task_ids", "tags", "target_project_id"} | OPTIONS)
    target, revision = dashboard.project_target(context, body.get("target_project_id")), None

    def given(*names):
        return {name: body[name] for name in names if name in body}

    if not tail:
        operation = "notes_create"
        arguments = {"title": body.get("title") or "Daily", "body": body.get("content", ""),
                     **given("pinned", "date", "task_ids", "tags"), **target}
    else:
        # The list leaves archived notes out, so the one to bring back is read by its id, with the same access rules.
        note = (dashboard.data(context, "notes_get", {"document_id": tail[0]})["document"] if tail[1:] == ["restore"]
                else dashboard.document_selector(context, tail[0], "notes_list", arguments=target))
        revision = note["revision"]
        arguments = {"document_id": note["id"],
                     "expected_content_hash": body.get("expected_content_hash", note["content_hash"]),
                     **(target if note["kind"] == "project_owned_note" else {})}
        match tail[1:]:
            case []:
                operation = "notes_update"
                if "content" in body:
                    arguments["body"] = body["content"]
                arguments["metadata"] = given("title", "pinned", "tags", "statuses", "ordubashy_visible")
            case ["upload"] if context.project_id is None:
                operation = "journal_upload_to_filer"
            case ["restore"]:
                operation, arguments["restore"] = "notes_delete", True
            case ["delete" | "upload" as action]:
                operation = "notes_" + action
            case _:
                raise not_found("Document action is not registered")
        if operation == "notes_upload":
            arguments.update(given("task_ids"))
        elif "task_ids" in body:
            raise invalid("Use relationship operations to change associations on an existing note")

    def shape(data):
        if not data.get("document"):
            return _ok(data)
        saved = dashboard.data(context, "notes_get", {"document_id": data["document"]["id"]})["document"]
        return dashboard.page_view(saved, context=context)
    return _done(dashboard.invoke(context, operation, arguments, dashboard.options(body, revision=revision)), shape)


def _write_context(dashboard, context, action, body):
    if action == "upload":
        arguments = dashboard.context_upload_args(body)
        return dashboard.context_upload_response(
            dashboard.invoke(context, "context_upload", arguments, dashboard.options(body)))
    if action == "save":
        checked_fields(body, {"path", "text", "expected_content_hash"} | OPTIONS, {"path", "text"})
        document = dashboard.document_selector(context, body["path"], prefix="context")
        operation = "context_document_update"
        arguments = {"document_id": document["id"], "body": body["text"],
                     "expected_content_hash": body.get("expected_content_hash", document["content_hash"])}
    elif action == "retry":
        checked_fields(body, {"id"} | OPTIONS, {"id"})
        document = dashboard.document_selector(context, body["id"], kinds=UPLOADS)
        operation, arguments = "context_retry", {"upload_id": document["id"]}
    else:
        raise not_found("Context action is not registered")
    result = dashboard.invoke(context, operation, arguments, dashboard.options(body, revision=document["revision"]))
    return _done(result, lambda data: {**_ok(data), "id": (data.get("document") or {}).get("id", document["id"])})


def _label_action(dashboard, context, action_id, body):
    checked_fields(body, {"add", "remove"} | OPTIONS)
    current = dashboard.data(context, "actions_get", {"action_id": action_id})["action"]
    removed = {label.casefold() for label in body.get("remove", [])}
    kept = [label for label in current["tags"] if label.casefold() not in removed]
    present = {label.casefold() for label in kept}
    tags = kept + [label for label in body.get("add", []) if label.casefold() not in present]
    return response(dashboard.invoke(context, "actions_correct", {"action_id": action_id, "tags": tags},
                                     dashboard.options(body, revision=current.get("revision"))))


def _assets(dashboard, context):
    groups = {"polished": [], "drafted": []}
    for row in dashboard.collection(context, "assets_list"):
        meta, folder = row["metadata"], PurePosixPath(row["path"]).parts[1]
        groups.setdefault(meta.get("group", folder), []).append({**row, **meta})
    return JSONResponse(groups)


def _asset(dashboard, context, selector):
    asset_id = dashboard.document_selector(context, selector, "assets_list")["id"]
    asset, store = dashboard.data(context, "assets_get", {"asset_id": asset_id})["asset"], dashboard.runtime.domains.documents.store
    with dashboard.runtime.database.read() as uow:
        content = store.read_bytes(store.get(context, asset["id"], uow, kinds={"asset"}), uow)
    media, disposition = asset["metadata"].get("media_type", "application/octet-stream"), "inline"
    if media not in INLINE_MEDIA:
        media, disposition = "application/octet-stream", "attachment"
    return Response(content, media_type=media, headers={
        "Content-Disposition": f'{disposition}; filename="{PurePosixPath(asset["path"]).name}"',
        "Cache-Control": "private, no-store"})


def _context_file(dashboard, request, context):
    path = request.query_params.get("p", "")
    document = dashboard.document_selector(context, path, "context_list", prefix="context")
    material = {key: document[key] for key in ("material_type", "origin", "tags") if key in document}
    return JSONResponse({
        "path": path, "dir": "context", "text": document["body"], "document_id": document["id"],
        "revision": document["revision"], "content_hash": document["content_hash"], "material": material,
        **({"filing": document["filing"]} if "filing" in document else {})})


def _context_search(dashboard, request, context):
    query = request.query_params.get("q", "").strip()
    rows = dashboard.collection(context, "context_search", {"query": query}) if len(query) >= 2 else []
    return JSONResponse({"q": query, "hits": [
        {**dashboard.context_item(row), "snippet": row["body"][:180],
         "n": max(1, row["body"].casefold().count(query.casefold()))} for row in rows]})


def _context_map(dashboard, request, context):
    """An upload's map and the trace of what its filing made."""
    upload = dashboard.document_selector(context, request.query_params.get("id", ""), kinds=UPLOADS)
    upload_id, name = upload["id"], _stem(upload["path"])
    maps = dashboard.collection(context, "context_maps_get", {"upload_id": upload_id})
    documents = _by_id(dashboard.collection(context, "context_list"))

    def made_here(row):
        return row["kind"] == "context_note" and (row["metadata"].get("from") in {name, upload_id} or any(
            ref.get("resource_type") == "documents" and ref.get("resource_id") == upload_id
            for ref in row.get("source_refs", [])))

    filed = upload["metadata"].get("result")
    if not isinstance(filed, dict):
        filed = {"notes": [row["id"] for row in documents.values() if made_here(row)]}
    notes = [dashboard.context_item(documents[key]) for key in filed.get("notes", []) if key in documents]
    topics = {str(PurePosixPath(documents[key]["path"]).parent).removeprefix("context/")
              for key in filed.get("topics", []) if key in documents}
    topics.update(str(PurePosixPath(note["path"]).parent) for note in notes)
    known = {key: row for row in documents.values() if row["kind"] == "context_person"
             for key in (row["id"], _stem(row["path"]))}
    named = [*filed.get("people", []), *(key for note in notes for key in note.get("people", []))]
    people = _by_id(known[key] for key in named if key in known)
    return JSONResponse({
        "id": name, "document_id": upload_id,
        "map": dashboard.map_view(max(maps, key=lambda row: row["created_at"]), upload) if maps else None,
        "trace": {
            "id": name, "document_id": upload_id, "where": "_dumps" if upload["kind"] == "context_dump" else "_inbox",
            "notes": notes, "topics": sorted(topics),
            "people": [{"slug": _stem(row["path"]), "name": row["metadata"].get("name", "")} for row in people.values()],
            "map": bool(maps)},
        # A map is no longer made by a job of its own; the dashboard still reads both keys.
        "mapping": False, "error": ""})


def _multipart_asset(content_type, body):
    """``(metadata, file arguments)`` of an upload form."""
    header = f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode()
    message = BytesParser(policy=policy.default).parsebytes(header + body)
    if not message.is_multipart() or message.defects:
        raise DomainError("invalid_request", "Malformed multipart upload")
    limits = {"group": 4096, "topic": 4096, "notes": 4096, "batch": 4096, "task_ids": 16384}
    fields, file = {}, None
    for part in message.iter_parts():
        name, payload = part.get_param("name", header="content-disposition"), part.get_payload(decode=True)
        if part.get_content_disposition() != "form-data" or payload is None or part.defects:
            raise DomainError("invalid_request", "Malformed multipart field")
        if name == "file" and file is None and part.get_filename():
            file = {"filename": part.get_filename(), "content_b64": base64.b64encode(payload).decode(),
                    "media_type": part.get_content_type()}
        elif name in fields or len(payload) > limits.get(name, -1):
            raise DomainError("invalid_request", "Unknown or repeated upload field")
        else:
            try:
                fields[name] = json.loads(payload) if name == "task_ids" else payload.decode("utf-8")
            except ValueError:
                raise DomainError("invalid_request", "Upload metadata must be UTF-8") from None
    if file is None:
        raise DomainError("invalid_request", "One asset file is required")
    return {name: value for name, value in fields.items() if value}, file


class DashboardCompatibility:
    LEARNING_HISTORY_LIMIT = 50
    LEARNING_CURSOR_MAX = 2000
    NOTE_PAGE_LIMIT = 100
    # What older filers stored beside an upload's summary; the current ``filing`` replaces it.
    UPLOAD_BOOKKEEPING = ("context_base", "context_filing", "result", "error", "attempts", "last_attempt", "processed", "filed_by")

    run_view = staticmethod(run_view)

    def __init__(self, runtime, *, terminals=None, background=None, local_files=None):
        if local_files is None:
            from qorqut.service.local import LocalFiles
            local_files = LocalFiles(runtime)
        self.runtime, self.terminals, self.background, self.local_files = runtime, terminals, background, local_files

    def invoke(self, context, operation, arguments=None, options=None):
        result = self.runtime.application.invoke(context, operation, arguments or {}, options)
        if result.status != "error":
            return result
        details = plain(result.error)
        code, message = details.pop("code"), details.pop("message")
        raise DomainError(code, message, **details)

    def data(self, context, operation, arguments=None):
        return plain(self.invoke(context, operation, arguments).data)

    def collection(self, context, operation, arguments=None, *, key="items"):
        """Every row, read in at most 100 pages."""
        rows, arguments = [], {"limit": 200, **(arguments or {})}
        for _ in range(100):
            page = self.data(context, operation, arguments)
            rows.extend(page[key])
            if not page.get("next_cursor"):
                return rows
            arguments["cursor"] = page["next_cursor"]
        raise DomainError("collection_too_large", "Use the paginated operation endpoint for this collection")

    def learning_page(self, context, operation, arguments):
        return plain(self.invoke(context, operation, arguments).data)

    @staticmethod
    def learning_page_tag(request, context, data):
        """Over the content itself: no change counter shows that a grant was revoked or a source redacted."""
        state = {"path": request.url.path, "query": sorted(request.query_params.items()), "scope": context.project_id,
                 "data": data}
        return f'W/"{canonical_hash(state)}"'

    def learning_revalidated(self, request, context, operation, arguments):
        """Always reads, which is what checks the authority, also before a 304."""
        data = self.learning_page(context, operation, arguments)
        headers = {"ETag": self.learning_page_tag(request, context, data), **NO_STORE}
        if request.headers.get("if-none-match") == headers["ETag"]:
            return Response(status_code=304, headers=headers)
        return JSONResponse(data, headers=headers)

    @classmethod
    def learning_cursor(cls, request, name):
        cursor = request.query_params.get(name)
        if cursor is not None and not 0 < len(cursor) <= cls.LEARNING_CURSOR_MAX:
            raise invalid(f"{name} must be a non-empty cursor under 2,000 characters")
        return cursor

    def learning_history_arguments(self, request):
        cursor, limit = self.learning_cursor(request, "cursor"), request.query_params.get("limit")
        arguments = {"limit": integer_parameter(limit, "limit", 1, 200) if limit else self.LEARNING_HISTORY_LIMIT}
        return arguments if cursor is None else {**arguments, "cursor": cursor}

    def learning_review_arguments(self, request, learning_id):
        cursors = {name: self.learning_cursor(request, name) for name in ("content_cursor", "evidence_cursor", "history_cursor")}
        return {"learning_id": learning_id, **{name: cursor for name, cursor in cursors.items() if cursor is not None}}

    @staticmethod
    def options(body, *, revision=None):
        automatic = {"idempotency_key": new_id()}
        if revision is not None:
            automatic["expected_revision"] = revision
        return InvocationOptions.from_mapping({**automatic, **{key: body[key] for key in OPTIONS & body.keys()}})

    @staticmethod
    def appearance(profile):
        shown = profile.get("presentation", {})
        return {"icon": shown.get("icon", "bot"), "color": shown.get("color", "#949BA5"),
                "kind": profile.get("role", {}).get("id", "")}

    def assignees(self, context):
        return self.data(context, "assignees_list")["assignees"]

    def assignee_id(self, context, value):
        """``value`` is an id or "kind:name"."""
        if value in (None, ""):
            return None
        matches = [row["id"] for row in self.assignees(context) if value == row["id"] or value == _member_label(row)]
        if len(matches) != 1:
            raise DomainError("invalid_assignee", "Select one active assignee of this project")
        return matches[0]

    def task_view(self, context, task, *, members=None):
        """``members``: the assignees by id, read here when not given."""
        if members is None:
            members = _by_id(self.assignees(context))
        owners = [_member_label(members[key]) for key in task.get("assignee_ids", []) if key in members]
        creator = members.get(task.get("created_by"))
        notes = [{**note, "at": note.get("created_at"), "by": note.get("created_by"),
                  "text": note.get("text", note.get("body", ""))} for note in task.get("notes", [])]
        return {**task, "created_by_name": (creator.get("name") or creator.get("display_name")) if creator else "",
                "created_by_kind": creator.get("kind") if creator else "", "owners": owners,
                "owner": owners[0] if owners else "", "created": task.get("created_at"), "updated": task.get("updated_at"),
                "notes": notes}

    async def global_route(self, request, context, parts):
        def page(**arguments):
            cursor = request.query_params.get("cursor")
            return {"scope": "shared", **arguments, **({"cursor": cursor} if cursor else {})}

        match [request.method, *parts]:
            case ["POST", "root", "context-library", upload_id, "retry" | "retract" as action]:
                body = await read_json(request)
                checked_fields(body, {"expected_revision", "idempotency_key"})
                return await _answer(self, context, "context_" + action, {"upload_id": upload_id}, self.options(body))
            case ["GET", "root", "context"]:
                return await in_worker(self.global_context_get, request, context)
            case ["GET", "root", "context-library"]:
                kind = request.query_params.get("kind", "context_note")
                return await _answer(self, context, "context_list", page(limit=50, kind=kind))
            case ["GET", "root", "context-library", document_id]:
                return await _answer(self, context, "context_get", page(document_id=document_id, max_chars=12000))
            case ["POST", "root", "context", "upload"]:
                body = await read_json(request)
                arguments = self.context_upload_args(body)
                return await in_worker(lambda: self.context_upload_response(
                    self.invoke(context, "context_upload", arguments, self.options(body))))
            case ["POST", "root", "context", "people"]:
                body = await read_json(request)
                checked_fields(body, {"query", "limit"} | OPTIONS)
                arguments = {key: body[key] for key in ("query", "limit") if key in body}
                return await _answer(self, context, "context_people_list", arguments, self.options(body))
            case ["POST", "root", "learnings" | "notes", *_]:
                return await in_worker(self.project_post, request, context, None, parts[1:], await read_json(request))
            case ["GET", "root", "learnings" | "notes", *_]:
                return await in_worker(self.project_get, request, context, None, parts[1:])
            case ["GET", "root", "env"]:
                return _json(await in_worker(self.local_files.environment_settings, context))
            case ["POST", "root", "env"]:
                body = await read_json(request)
                checked_fields(body, {"pairs"}, {"pairs"})
                return _json(await in_worker(self.local_files.replace_environment, context, body["pairs"]))
            case [_, "routines", *_] | [_, "root", "routines", *_] | [_, "filer"] | [_, "bridge", "status"]:
                body = await read_json(request) if request.method == "POST" else {}
                return await in_worker(self.background_global, request, context, parts, body)
        return await in_worker(_global_read, self, request, context, parts)

    async def project_route(self, request, context, project, tail):
        if request.method == "GET":
            return await in_worker(self.project_get, request, context, project, tail)
        if request.method != "POST":
            raise not_found(UNKNOWN_ENDPOINT)
        if tail == ["assets", "upload"]:
            return await self.asset_upload(request, context)
        return await in_worker(self.project_post, request, context, project, tail, await read_json(request))

    def project_get(self, request, context, project, tail):
        match tail:
            case ["env"]:
                return _json(self.local_files.environment_settings(context))
            case ["git"]:
                return JSONResponse(self.local_files.git_recent(context.project_id))
            case ["task", task_id]:
                task = self.data(context, "tasks_get", {"task_id": task_id})["task"]
                return JSONResponse({"task": self.task_view(context, task)})
            case ["tasks"]:
                return _tasks(self, request, context)
            case ["log"]:
                return _log(self, request, context)
            case ["live"]:
                return _live(self, request, context)
            case ["routines", *rest]:
                return self.routine_get(request, context, rest)
            case ["learnings"]:
                return _learnings(self, request, context)
            case ["learnings", "history"]:
                return self.learning_revalidated(request, context, "learnings_legacy_pending",
                                                 self.learning_history_arguments(request))
            case ["learnings", learning_id, "review"]:
                return self.learning_revalidated(request, context, "learnings_review_get",
                                                 self.learning_review_arguments(request, learning_id))
            case ["learnings", learning_id]:
                return response(self.invoke(context, "learnings_get", {"learning_id": learning_id}))
            case ["learnings", learning_id, "intake"]:
                return response(self.invoke(context, "learnings_intake_status", {"learning_id": learning_id}))
            case ["jobs", job_id]:
                return response(self.invoke(context, "jobs_get", {"job_id": job_id}))
        return self.document_get(request, context, tail)

    def project_post(self, request, context, project, tail, body):
        match tail:
            case ["env"]:
                checked_fields(body, {"pairs"}, {"pairs"})
                return _json(_ok(self.local_files.replace_environment(context, body["pairs"])))
            case ["routines", *_]:
                return self.routine_refused()
            case ["learnings", learning_id, "intake", "retry"]:
                checked_fields(body, ())
                result = self.runtime.background.learnings.resume_intake(context, learning_id)
                return response(result) if hasattr(result, "status") else JSONResponse(_ok(plain(result)))
            case ["learnings", learning_id, "state" | "edit" | "keep-both" as action]:
                return _change_learning(self, context, learning_id, action, body)
            case ["task"]:
                return _create_task(self, context, body)
            case ["task", task_id] | ["task", task_id, _]:
                return _change_task(self, context, task_id, tail[2:], body)
        return self.document_post(context, tail, body)

    @staticmethod
    def journal_uploads(documents, uow):
        """The uploads made from each journal page among ``documents``, by its id. The caller has checked the access."""
        from qorqut_operations.documents.journal_access import JOURNAL_KINDS
        found = {row["id"]: [] for row in documents if row.get("kind") in JOURNAL_KINDS}
        pages = list(found)
        while pages:
            batch, pages = pages[:200], pages[200:]
            for row in uow.connection.execute(
                    "SELECT * FROM documents WHERE kind='context_upload' AND json_extract(metadata_json, '$.journal_source_id') "
                    f"IN ({','.join('?' * len(batch))}) ORDER BY created_at, id", batch):
                upload = decode_row(row)
                found[upload["metadata_json"]["journal_source_id"]].append(upload)
        return found

    @staticmethod
    def note_page_key(document):
        """``(pinned, last edit, id)``: pinned pages come first, then the newest edit, then the lowest id."""
        meta = document["metadata"]
        return _pinned(meta), str(meta.get("updated") or document.get("updated_at") or ""), document["id"]

    @staticmethod
    def note_page_cursor(key):
        """Names the last row of a page by its key."""
        return base64.urlsafe_b64encode(json.dumps(list(key)).encode()).decode()

    @staticmethod
    def note_page_after(cursor):
        if not cursor:
            return None
        try:
            key = tuple(json.loads(base64.urlsafe_b64decode(cursor.encode("ascii"))))
            if tuple(map(type, key)) == (bool, str, str):
                return key
        except (ValueError, TypeError):
            pass
        raise invalid("Invalid notes page cursor")

    @staticmethod
    def note_page_follows(key, after):
        (pinned, edited, identity), (last_pinned, last_edited, last_identity) = key, after
        if pinned != last_pinned:
            return last_pinned
        return edited < last_edited or edited == last_edited and identity > last_identity

    @classmethod
    def note_page_rows(cls, rows, after=None):
        ordered = sorted(sorted(rows, key=lambda row: row["id"]), key=lambda row: cls.note_page_key(row)[:2], reverse=True)
        return [row for row in ordered if after is None or cls.note_page_follows(cls.note_page_key(row), after)]

    def page_view(self, document, uow=None, context=None, *, journal_uploads=None):
        """``context`` is the caller, who decides what a filing's error shows; ``journal_uploads`` are read when not given."""
        from qorqut_operations.documents.journal_access import JOURNAL_KINDS
        from qorqut_operations.documents.note_snapshot import snapshot_hash
        meta, body, documents = document["metadata"], document.get("body", ""), self.runtime.domains.documents
        created, updated, upload_id = document.get("created_at", ""), document.get("updated_at", ""), meta.get("upload_id")
        filing, submissions = None, []

        def reading():
            return self.runtime.database.read() if uow is None else nullcontext(uow)

        if upload_id:
            with reading() as unit:
                upload = unit.repository("documents", project_id=document["project_id"]).get(upload_id)
                if upload and upload["kind"] in UPLOADS:
                    filing = documents.source_filing(unit, context, upload)
        with reading() as unit:
            if document.get("kind") in JOURNAL_KINDS:
                if journal_uploads is None:
                    journal_uploads = self.journal_uploads([document], unit)[document["id"]]
                for upload in journal_uploads:
                    source = upload["metadata_json"]
                    revision, content = source.get("journal_source_revision"), source.get("journal_source_hash")
                    submissions.append({
                        "uploadId": upload["id"], "sourceRevision": revision, "sourceHash": content,
                        "sourceDate": source.get("journal_source_date"), "createdAt": source.get("journal_uploaded_at"),
                        "changedSinceSubmission": (revision, content) != (document.get("revision"), document.get("content_hash")),
                        "filing": documents.source_filing(unit, context, upload)})
        return {
            **{key: value for key, value in document.items() if key != "body"}, "filing": filing,
            "filerSubmissions": submissions,
            "changedSinceUpload": bool(upload_id) and meta.get("upload_snapshot_hash") != snapshot_hash(body, meta),
            "title": meta.get("title", ""), "content": body, "ordubashyVisible": meta.get("ordubashy_visible", True) is True,
            "tags": list(meta.get("tags", [])), "authorId": meta.get("author_id", ""), "date": meta.get("date", created[:10]),
            "pinned": _pinned(meta), "statuses": meta.get("statuses", {}), "createdAt": meta.get("created", created),
            "updatedAt": meta.get("updated", updated), "uploaded": meta.get("uploaded", ""),
            "uploadId": meta.get("upload_id", "")}

    @staticmethod
    def project_target(context, supplied):
        """The project id a note request states itself; the operation compares it with the selected project."""
        if supplied is None and context.project_id is not None and context.agent_id is None:
            raise invalid("Project notes require target_project_id")
        return {} if supplied is None else {"target_project_id": supplied}

    def document_selector(self, context, selector, operation="context_list", *, prefix=None, kinds=None, arguments=None):
        """The one document with this id or path (below ``prefix``), or without a prefix with this file stem."""
        if (not isinstance(selector, str) or not selector or selector.startswith("/") or "\\" in selector
                or ".." in PurePosixPath(selector).parts):
            raise invalid("A registered document selector is required")
        path = f"{prefix}/{selector}" if prefix else selector

        def named(row):
            return selector == row["id"] or path == row["path"] or prefix is None and selector == _stem(row["path"])

        rows = self.collection(context, operation, arguments)
        matches = [row for row in rows if (kinds is None or row["kind"] in kinds) and named(row)]
        if len(matches) != 1:
            raise not_found("Registered document was not found unambiguously in this project")
        return matches[0]

    def context_item(self, document):
        meta, body, path = document["metadata"], document.get("body", ""), PurePosixPath(document["path"])
        kind = ITEM_KINDS.get(document["kind"], "note")
        upload = kind in ("inbox", "dump")
        if upload and "filing" in document:
            meta = {key: value for key, value in meta.items() if key not in self.UPLOAD_BOOKKEEPING}
            meta["filing"] = document["filing"]
        return {**meta, "id": path.stem if upload else document["id"], "document_id": document["id"],
                "path": str(PurePosixPath(*path.parts[1:])), "kind": kind, "title": meta.get("title", path.stem),
                "revision": document["revision"], "content_hash": document["content_hash"],
                "summary": meta.get("summary", ""), "text": body, "chars": len(body), "preview": _excerpt(body),
                "at": meta.get("at", document.get("created_at", ""))}

    @staticmethod
    def map_view(document, upload):
        """The stored outline, or without one the body's nested lists below its last main heading."""
        meta = document["metadata"]
        title, outline = meta.get("title", "Map"), meta.get("outline")

        def node(text):
            return {"text": text, "children": []}

        if outline is None:
            outline = [node(title)]
            open_nodes, heading = outline[:], False
            for token in MarkdownIt("commonmark").parse(document.get("body", "")):
                current = open_nodes[-1]
                if token.type == "list_item_open":
                    open_nodes.append(node(""))
                    current["children"].append(open_nodes[-1])
                elif token.type == "list_item_close":
                    open_nodes.pop()
                elif token.type == "inline":
                    if len(open_nodes) > 1:
                        current["text"] = f"{current['text']} {token.content}".strip()
                    elif heading:
                        current["text"] = token.content
                heading = token.type == "heading_open" and token.tag == "h1"

        def count(nodes):
            return len(nodes) + sum(count(child.get("children", [])) for child in nodes)

        return {**meta, "document_id": document["id"], "id": _stem(upload["path"]),
                "at": meta.get("at", meta.get("created", document.get("created_at", ""))), "nodes": count(outline),
                "tree": outline[0] if len(outline) == 1 else {"text": title, "children": outline}}

    @staticmethod
    def person_notes(document):
        """The Notes section; without one the body less its Summary sections, except for a legacy person."""
        body = document.get("body", "")
        lines, tokens = body.splitlines(), MarkdownIt("commonmark").parse(body)
        headings = [(int(token.tag[1:]), text.content, *token.map) for token, text in zip(tokens, tokens[1:])
                    if token.type == "heading_open"]
        summaries = []
        for place, (level, title, start, below) in enumerate(headings, 1):
            if level != 2 or title not in ("Notes", "Summary"):
                continue
            end = next((later[2] for later in headings[place:] if later[0] <= 2), len(lines))
            if title == "Notes":
                return "\n".join(lines[below:end]).strip()
            summaries.append(slice(start, end))
        if document["metadata"].get("legacy_source"):
            return ""
        for section in reversed(summaries):
            del lines[section]
        return "\n".join(lines).strip()

    def context_queue(self, context):
        from qorqut_context.integration.filing.queue_status import context_queue_summary
        with self.runtime.database.read() as uow:
            return context_queue_summary(uow.connection, context.project_id)

    def context_processes_view(self, context):
        return {"context_queue": self.context_queue(context)}

    def global_context_get(self, request, context):
        checked_fields(dict(request.query_params), {"view"}, {"view"})
        if request.query_params["view"] != "processes":
            raise invalid("Only the processes view is available for Global Context")
        if context.project_id is not None:
            raise DomainError("scope_required", "The Global Context process view is read without a selected project")
        with self.runtime.database.read() as uow:
            if context.principal_kind != "human" or not is_installation_owner(context, uow):
                raise forbidden("Global Context process state is an owner view")
        return _json(self.context_processes_view(context))

    def context_view(self, context):
        documents = self.collection(context, "context_list")
        shelves = {kind: [] for kind in ("topic", "person", "note", "inbox", "dump", "map", "pillar")}
        for document in documents:
            if document["path"].startswith("context/"):
                item = self.context_item(document)
                shelves[item["kind"]].append(item)
        people = [{**item, "slug": _stem(item["path"]), "name": item.get("name", item["title"]), "mentions": []}
                  for item in shelves["person"]]
        people_by_ref = {ref: person for person in people for ref in (person["document_id"], person["slug"])}
        topics, by_path = [], {}
        for item in sorted(shelves["topic"], key=lambda item: (len(PurePosixPath(item["path"]).parts), item["path"])):
            folder = PurePosixPath(item["path"]).parent
            topic = {**item, "path": str(folder), "slug": folder.name, "children": [], "notes": [], "titles": {}, "paths": {},
                     "previews": {}, "summaries": {}, "also": {}, "people": {}, "from": {}, "meta": {}}
            topics.append(topic)
            by_path[topic["path"]] = topic
        path_by_ref = {ref: path for path, topic in by_path.items() for ref in (topic["document_id"], path)}
        # Copies, so that no topic holds itself; they share the lists the notes fill below.
        copies = [{key: value for key, value in topic.items() if key != "related_topics"} for topic in topics]
        for topic in topics:
            topic["related_topics"] = [copy for copy in copies if topic["document_id"] in copy.get("parent_ids", [])]
        for item in shelves["note"]:
            name = item["document_id"]
            mentioned = [people_by_ref[ref] for ref in item.get("people", []) if ref in people_by_ref]
            related = {person["slug"]: person for person in mentioned}
            for person in related.values():
                person["mentions"].append(item["path"])
            also = [path_by_ref[ref] for ref in (*item.get("also", []), *item.get("also_topic_ids", [])) if ref in path_by_ref]
            shown = {"titles": item["title"], "paths": item["path"], "previews": item["preview"], "summaries": item["summary"],
                     "also": list(dict.fromkeys(also)), "people": list(related), "from": item.get("from", ""), "meta": item}
            for ref in item.get("topic_ids", []):
                if ref in path_by_ref:
                    topic = by_path[path_by_ref[ref]]
                    topic["notes"].append(name)
                    for key, value in shown.items():
                        topic[key][name] = value
        by_id = _by_id(documents)
        maps = [self.map_view(document, by_id[document["metadata"]["upload_id"]]) for document in documents
                if document["kind"] == "context_map" and document["metadata"].get("upload_id") in by_id]
        mapped = {item["id"] for item in maps}
        return {"tree": {"path": "", "slug": "", "children": topics}, "pillars": [item["path"] for item in shelves["pillar"]],
                "inbox": shelves["inbox"], "dumps": [{**item, "map": item["id"] in mapped} for item in shelves["dump"]],
                "maps": maps, "people": people, "context_queue": self.context_queue(context),
                "graph": self.data(context, "context_graph_get", {})}

    def document_get(self, request, context, tail):
        match tail:
            case ["notes"]:
                return _watched(self, request, context, DOCUMENT_KINDS, lambda: _notes(self, request, context))
            case ["notes", selector]:
                return _watched(self, request, context, DOCUMENT_KINDS, lambda: _note(self, request, context, selector))
            case ["assets"]:
                return _assets(self, context)
            case ["asset", _, *_]:
                return _asset(self, context, "/".join(tail[1:]))
            case ["context"]:
                def produce():
                    view = request.query_params.get("view")
                    if view == "graph":
                        return JSONResponse({"graph_only": True, "graph": self.data(context, "context_graph_get", {})})
                    return JSONResponse(self.context_processes_view(context) if view == "processes" else self.context_view(context))
                return _watched(self, request, context, DOCUMENT_KINDS, produce)
            case ["context", "file"]:
                return _context_file(self, request, context)
            case ["context", "search"]:
                return _context_search(self, request, context)
            case ["context", "map"]:
                return _context_map(self, request, context)
            case ["context", "person", selector]:
                person = self.document_selector(context, selector, "context_people_list")
                return JSONResponse({**self.context_item(person), "slug": _stem(person["path"]), "body": person["body"],
                                     "notes_text": self.person_notes(person)})
        raise not_found(UNKNOWN_ENDPOINT)

    @staticmethod
    def context_upload_args(body):
        checked_fields(body, {"text", "notes", "topic", "task_ids", "transcript"} | OPTIONS, {"text"})
        arguments = {"body": body["text"], "title": body.get("topic") or body.get("notes") or "Context upload",
                     "source": "dashboard", "task_ids": body.get("task_ids", [])}
        return {**arguments, "transcript": body["transcript"]} if "transcript" in body else arguments

    @staticmethod
    def context_upload_response(result):
        if result.status != "accepted":
            return response(result)
        document = plain(result.data["document"])
        return JSONResponse({**result.to_dict(), "ok": True, "id": _stem(document["path"]), "document_id": document["id"],
                             "path": document["path"].removeprefix("context/")}, 202)

    def document_post(self, context, tail, body):
        match tail:
            case ["notes", *rest]:
                return _write_note(self, context, rest, body)
            case ["context", action]:
                return _write_context(self, context, action, body)
            case ["log", action_id, "labels"]:
                return _label_action(self, context, action_id, body)
        raise not_found(UNKNOWN_ENDPOINT)

    async def asset_upload(self, request, context):
        from qorqut_operations.assets.operations import MAX_BYTES
        limit, content_type = MAX_BYTES + 65536, request.headers.get("content-type", "")
        check_body_length(request, limit)
        if not content_type.lower().startswith("multipart/form-data;"):
            raise DomainError("invalid_request", "Asset upload requires multipart/form-data")
        body = bytearray()
        async for chunk in request.stream():
            body += chunk
            if len(body) > limit:
                raise DomainError("payload_too_large", "Asset exceeds the upload size limit")
        fields, file = _multipart_asset(content_type, body)
        result = await in_worker(lambda: self.invoke(context, "assets_upload", {**fields, **file}, self.options({})))
        return _done(result, lambda data: {**_ok(data["asset"]), **data["asset"].get("metadata", {})})

    @staticmethod
    def log_view(row):
        when, text = row["occurred"], row["text"]
        instant = when.get("instant") or when.get("date") or ""
        actor = (row.get("performed_by") or row.get("recorded_by") or {}).get("id", "")
        return {**row, "id": row["action_id"], "detail": "" if text == row["summary"] else text, "labels": row["tags"],
                "occurred_at": instant, "occurred_date": when.get("date"), "ts": instant, "refs_json": row["refs"],
                "occurred_hour": when.get("hour"), "time_precision": when.get("precision"),
                "time_zone": when.get("time_zone"), "refs": row["refs"], "actor_id": actor, "actor": actor}

    def select_project(self, context, selector):
        """The caller's context for reviewing the project with this id or slug."""
        if not isinstance(selector, str) or not selector:
            raise DomainError("scope_required", "Select an explicit review project")
        with self.runtime.database.read() as uow:
            row = uow.connection.execute("SELECT id FROM projects WHERE id=? OR slug=?", (selector, selector)).fetchone()
            if row is None or row["id"] not in context.allowed_project_ids:
                raise not_found("Selected project is not available to this principal")
            return self.runtime.policy.context_for(context.principal_id, project_id=row["id"], review_project_id=row["id"], uow=uow)

    def routine_view(self, context, row):
        cron, zone, due = row["schedule"], row["timezone"], None
        if row["status"] == "active":
            due = row.get("next_at")
            if not due and cron:
                slots = _slots(self, context, cron, zone)
                due = slots[0]["utc"] if slots else None
        if row["scope"] == "global":
            scope, location, review = "global", "global", {"kind": "global"}
        else:
            project_id = context.project_id
            scope, location, review = "project", "project:" + project_id, {"kind": "project", "project_id": project_id}
        return {**row, "scope": scope, "key": f"{row['namespace']}/{row['id']}", "location": location, "review_scope": review,
                "when": cron, "tz": zone, "zone": zone, "next": due, "timeout": row["timeout_seconds"],
                "why": row.get("why", ""), "run": [row["program"]], "commit": []}

    def script_rows(self, context, *, global_scope, schedules=None):
        """The routines of the script schedules that have not ended. ``schedules(place)`` reads those of a scope."""
        def read(place):
            return self.collection(place, "schedules_list", {"kind": "script"}, key="schedules")

        def listed(place, scope):
            return [row["routine"] for row in (schedules or read)(place)
                    if row.get("routine") and row["status"] != "ended" and row["scope"] == scope]
        if global_scope:
            return listed(context, "global")
        return listed(context, "project") + (listed(_global(context), "global") if _manages_global(context) else [])

    def owner_routines(self, context, schedules, views):
        """The ``routines`` of ``GET /root/routines``, or with a project selected of ``GET /project/<slug>/routines``. ``views``
        keeps them by id from one scope to the next, for every project lists the Global ones too."""
        everywhere = context.project_id is None
        if everywhere and self.background is None:
            raise DomainError("operation_unavailable", NO_BACKGROUND)
        if everywhere and not _manages_global(context):
            raise forbidden("Global routines require the registered global capability")
        rows = self.script_rows(context, global_scope=everywhere, schedules=schedules)
        for row in rows:
            if row["id"] not in views:
                views[row["id"]] = self.routine_view(context, row)
        return [views[row["id"]] for row in rows]

    def routine_history(self, context, *, limit=50, global_scope=False, routine_id=None, hourly=False):
        arguments = {"schedule_id": routine_id} if routine_id else {}
        arguments |= {"runs": True, "view": "hourly" if hourly else "recent", "limit": limit or 200}
        rows = [] if global_scope else self.data(context, "schedules_history", arguments)["runs"]
        if global_scope or _manages_global(context):
            rows += self.data(context, "schedules_history", {**arguments, "scope": "global"})["runs"]
        else:
            # A project's history may hold its share of a global routine, which would pass for the whole cost.
            rows = [row for row in rows if row["namespace"] != "global"]
        if hourly:
            return rows
        with self.runtime.database.read() as uow:
            projects, definitions = _routine_names(uow)
        return recent_runs(rows, limit=limit, projects=projects, definitions=definitions)

    def live_routine_failures(self, context, now):
        """The failed groups of the last 24 hours, with the identities ``routine_history`` gives them."""
        since = (now - timedelta(hours=24)).isoformat().replace("+00:00", "Z")
        queries = [("project_id IS ? AND namespace!='global'", (context.project_id, since))]
        if _manages_global(context):
            queries.append(("namespace='global'", (since,)))
        with self.runtime.database.read() as uow:
            rows = [decode_row(row) for scope, values in queries for row in uow.connection.execute(
                f"SELECT * FROM routine_runs WHERE {scope} AND started_at>=? AND state='failed'", values)]
            projects, definitions = _routine_names(uow)
        return recent_runs(rows, limit=None, projects=projects, definitions=definitions)

    def live_platform_signoffs(self, context, since):
        """``(rows, cursor)``: every pending platform action and, after a cursor, whatever changed since, in any state.

        A cursor is bound to the filter it came from, so the two reads cannot share one."""
        def read(**filters):
            return self.data(context, "signoffs_list", {"category": "platform_action", **filters})

        rows, position = [], {}
        for _ in range(100):
            page = read(states=["pending"], limit=100, **position)
            rows += page["items"]
            if not page.get("has_more"):
                break
            position = {"cursor": page["next_cursor"]}
        else:
            raise DomainError("collection_too_large", "Use the paginated signoffs endpoint for this project")
        changed = read(updated_after=since, limit=100) if since else read(limit=1)
        if since:
            rows += changed["items"]
        return list(_by_id(rows).values()), changed["updated_cursor"]

    def routine_processes_view(self, context, *, global_scope):
        if not self.background:
            return {"current": None, "queued": 0, "invalid": [], "error": NO_BACKGROUND}
        status = self.background.status(None if global_scope else context.project_id)
        return {key: status[key] for key in ("current", "running", "queues", "queued", "invalid")}

    def routine_get(self, request, context, tail, *, global_scope=False):
        match tail:
            case [] if request.query_params.get("view") == "processes":
                return _watched(self, request, context, {"jobs_routines"}, lambda: JSONResponse(
                    self.routine_processes_view(context, global_scope=global_scope)))
            case []:
                rows, background = self.script_rows(context, global_scope=global_scope), self.background
                status = (background.routine_status(context) if background
                          else {"current": None, "queued": [], "invalid": [], "error": NO_BACKGROUND})
                programs = [{key: value for key, value in program.definition.items() if key in PROGRAM_FIELDS}
                            for program in (background.programs if background else ())]
                return JSONResponse({
                    "enabled": background is not None, "routines": [self.routine_view(context, row) for row in rows],
                    "current": status["current"], "queued": status["queued"], "error": status["error"],
                    "root": _manages_global(context), "invalid": status["invalid"], "programs": programs,
                    "hourly": hourly_runs(self.routine_history(context, global_scope=global_scope, hourly=True))})
            case ["next"]:
                query = request.query_params
                cron = query.get("when", query.get("schedule", ""))
                return JSONResponse({"next": _slots(self, context, cron, query.get("tz") or query.get("timezone") or "UTC")})
            case ["runs"] | [_, "runs"]:
                limit = integer_parameter(request.query_params.get("n", "50"), "Run limit", 1, 200)
                return JSONResponse(self.routine_history(context, limit=limit, global_scope=global_scope,
                                                         routine_id=tail[0] if len(tail) == 2 else None))
            case [schedule_id]:
                schedule = self.data(context, "schedules_get", {"schedule_id": schedule_id})["schedule"]
                if schedule["kind"] != "script" or not schedule.get("routine"):
                    raise not_found("Routine does not exist in this scope")
                return JSONResponse({"routine": schedule["routine"]})
        raise not_found("Routine endpoint is not registered")

    def routine_refused(self):
        raise not_found("Routines are read-only here; Ordubashy and the owner manage them as script schedules")

    def background_global(self, request, context, parts, body):
        """The routines, filer and bridge of Global or of the review project the request names."""
        if self.background is None:
            raise DomainError("operation_unavailable", NO_BACKGROUND)
        query, location = request.query_params, body.get("location", "")
        if not isinstance(location, str):
            raise invalid("Routine location must be a string")
        root = parts[:2] == ["root", "routines"]
        place, _, named = location.partition(":")
        if root or place == "global":
            if location.startswith("global:") or any(key in given for key in ("review_project_id", "project")
                                                     for given in (body, query)):
                raise invalid("Global routines no longer accept a review project; use the Global workspace")
            context = _global(context)
        else:
            selector = body.get("review_project_id") or query.get("review_project_id") or query.get("project")
            if location.startswith("project:"):
                if selector and selector != named:
                    raise invalid("Routine location and review project disagree")
                selector = named
            context = self.select_project(context, selector)
        if root:
            if not _manages_global(context):
                raise forbidden("Global routines require the registered global capability")
            if request.method != "GET":
                return self.routine_refused()
            return self.routine_get(request, context, parts[2:], global_scope=True)
        if parts[:1] == ["routines"] and request.method == "POST":
            self.routine_refused()
        match [request.method, *parts]:
            case ["GET", "routines", "costs"]:
                since = query.get("since")
                if query.get("days"):
                    days = integer_parameter(query["days"], "Cost interval", 1, 3660)
                    since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
                return JSONResponse(self.data(context, "schedules_script_costs", {"since": since} if since else {}))
            case ["GET", "routines"]:
                return self.routine_get(request, context, [])
            case ["GET", "filer"]:
                kinds = {"context.file"}
            case ["GET", "bridge", "status"]:
                kinds = {"platform.dispatch", "platform.reconcile", "platform.cancel"}
            case _:
                raise not_found("Background endpoint is not registered")
        status = self.background.status(context.project_id)
        status["recent"] = [row for row in status["recent"] if row["kind"] in kinds]
        if status["current"] and status["current"]["kind"] not in kinds:
            status["current"] = None
        status["queued"] = sum(row["state"] == "queued" for row in status["recent"])
        return JSONResponse(status)
