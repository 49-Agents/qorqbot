from dataclasses import replace

from qorqut_operations.contracts import DomainError, InvocationOptions, canonical_hash, utc_now

from .queue.queue import require

EXCERPT_BYTES = 4000
TITLE_BYTES = 1000
_READS = {"task": ("tasks", "tasks_get"), "document": ("documents", "context_get")}


def _clipped(value, limit):
    return value.encode()[:limit].decode(errors="ignore")


class ActionEvidence:
    """The excerpts of an Action's linked task and document, for the interpreting model only.

    They are read under one caller's authority, while published Context is shared, so nothing may publish them. This runs
    in the transaction of the Action's writer, so every read must stay small."""

    def __init__(self, application):
        self.application = application

    def __call__(self, ctx, revision, uow):
        refs, observed_at, result = revision["snapshot_json"].get("refs", {}), utc_now(), []
        for kind in filter(refs.get, _READS):
            try:
                found = self.read(ctx, revision, uow, kind, refs[kind])
            except (DomainError, OSError):  # Every failure looks the same, and none may refuse the Action.
                found = {"kind": kind, "id": refs[kind], "status": "unavailable"}
            result.append({**found, "observed_at": observed_at})
        return result

    @staticmethod
    def scope(ctx, revision, uow, table, identity):
        """The project that holds the reference, None for the shared one, among those of the Action the caller may read."""
        visible = {None, *ctx.allowed_project_ids} & {
            None, revision["project_id"], *revision["snapshot_json"].get("project_ids", [])}
        holders = [row[0] for row in uow.connection.execute(f"SELECT project_id FROM {table} WHERE id=?", (identity,))
                   if row[0] in visible]
        require(len(holders) == 1, "Evidence reference is unavailable", "not_found")
        return holders[0]

    def read(self, ctx, revision, uow, kind, identity):
        app, (table, operation), is_task = self.application, _READS[kind], kind == "task"
        project_id = self.scope(ctx, revision, uow, table, identity)
        selected = (replace(ctx, project_id=None, review_project_id=None) if project_id is None
                    else ctx.select_project(project_id))
        descriptor = app.registry.get(operation)
        arguments = app.registry.bind_arguments(operation, {
            f"{kind}_id": identity, "scope": "project" if project_id else "global" if is_task else "shared",
            **({"notes_limit": 0} if is_task else {"max_chars": EXCERPT_BYTES})})
        decision = app.authorize(selected, descriptor, (), uow, namespace=app.namespace(selected, descriptor, arguments),
                                 arguments=arguments)
        require(decision.mode == "allow", "Evidence read is not allowed", "forbidden")
        if is_task:
            found = descriptor.read(selected, arguments, InvocationOptions(), uow)
        else:  # The document operation itself would load the whole library.
            library = getattr(app, "document_library", None)
            require(library is not None, "The document library is not composed", "operation_unavailable")
            found = library.excerpt(selected, arguments, uow)
        row = found[kind]
        require(is_task or not (row["metadata_stale"] or row["archived"]), "Evidence source is unavailable",
                "revision_conflict")
        body = row.get("overview", "") if is_task else row["body"]
        title, excerpt = _clipped(row["title"], TITLE_BYTES), _clipped(body, EXCERPT_BYTES)
        return {"kind": kind, "id": identity, "project_id": project_id, "status": "available", "revision": row["revision"],
                "title": title, "excerpt": excerpt,
                **({"content_hash": canonical_hash({"title": row["title"], "overview": body, "status": row["status"]}),
                    "hash_of": "task_fields", "task_status": row["status"]} if is_task
                   else {"content_hash": row["content_hash"], "hash_of": "document_bytes"}),
                "truncated": (title, excerpt) != (row["title"], body) or not (is_task or found["complete"])}
