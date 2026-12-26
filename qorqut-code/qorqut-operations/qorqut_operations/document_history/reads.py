from __future__ import annotations

from qorqut_agentic.behavior.tool_help import text as instruction_text
from qorqut_docs_versioning import HistoryStore, NotFound

from qorqut_operations.application.plans import schema
from qorqut_operations.application.registry import OperationDescriptor
from qorqut_operations.contracts import DomainError
from qorqut_operations.team_channel import is_installation_owner
from .text import namespace

NUMBER = {"type": "integer", "minimum": 1}
LIMIT = {**NUMBER, "maximum": 200}
VERSION = ("content_sha256", "author_id", "created_at", "reason", "restored_from_version")
EVENT = ("sequence", "event_id", "kind", "actor_id", "summary", "subject_type", "subject_id", "data", "occurred_at", "recorded_at")


def _view(value, names):
    return {name: getattr(value, name) for name in names}


def _version(value, *more):
    return {"history_version": value.version, **_view(value, (*VERSION, *more))}


class DocumentHistory:
    """``store`` is the document store. ``source_resolvers`` maps each further source kind to ``resolver(ctx, source_id, uow)``, which
    checks the caller and returns the history namespace, the history document id and the current revision. ``private_kinds`` maps the
    document kinds that have a reader of their own to the message that names it."""

    def __init__(self, store, *, source_resolvers, private_kinds):
        resolvers, private = dict(source_resolvers), dict(private_kinds)
        if "document" in resolvers or not all(map(callable, resolvers.values())):
            raise TypeError("Further history sources are callable resolvers; the document source is built in")
        if not all(isinstance(text, str) for pair in private.items() for text in pair):
            raise TypeError("A private kind maps to the message naming its own reader")
        self.store, self.resolvers, self.private_kinds = store, resolvers, private
        self.source_kinds = ("document", *resolvers)

    def register(self, registry):
        for name, properties, required, description, read, fields in (
                ("document_history_get", {
                    "source_kind": {"enum": [*self.source_kinds]}, "source_id": {"type": "string", "minLength": 1, "maxLength": 600},
                    "version": NUMBER, "from_version": NUMBER, "to_version": NUMBER, "before_version": NUMBER, "limit": LIMIT},
                 ("source_kind", "source_id"), instruction_text("reads-owner-shared-content-history-of-one-document-in"), self.get,
                 {"scope_kinds": frozenset({"project", "global"}), "global_capability": "read_global_context"}),
                ("project_history_list", {"source": {"enum": ["core"]}, "before_sequence": NUMBER, "limit": LIMIT}, (),
                 instruction_text("reads-owner-the-selected-project-s-recorded-activity-facts"), self.events, {})):
            registry.register(OperationDescriptor(
                name, schema(properties, required), effect_kind="read", supports_signoff=False, owner_only=True,
                exposure=frozenset({"dashboard"}), resolve_namespace=lambda ctx, args: namespace(ctx.project_id),
                description=description, read=read, **fields))
        return self

    @staticmethod
    def owner(ctx, uow):
        if not is_installation_owner(ctx, uow):
            raise DomainError("forbidden", "Only the installation owner can read document history")

    def get(self, ctx, args, options, uow):
        """One version, the diff of two, or a page of versions without their content."""
        self.owner(ctx, uow)
        given = args.keys()
        diff = given & {"from_version", "to_version"}
        if ("version" in given) + bool(diff) + bool(given & {"before_version", "limit"}) > 1:
            raise DomainError("validation_error", "Choose one of version, from_version/to_version, or before_version/limit")
        if len(diff) == 1:
            raise DomainError("validation_error", "A diff needs both from_version and to_version")
        space, document_id, revision = self._source(ctx, args["source_kind"], args["source_id"], uow)
        store = HistoryStore(uow.connection)
        try:
            if "version" in given:
                result = {"version": _version(store.get_document(space, document_id, version=args["version"]), "content")}
            elif diff:
                ends = {name: args[name] for name in ("from_version", "to_version")}
                result = {**ends, "diff": store.diff_document(space, document_id, *ends.values())}
            else:
                page = store.list_versions(space, document_id, before_version=args.get("before_version"), limit=args.get("limit", 50))
                result = {"versions": [_version(item) for item in page.versions], "next_before_version": page.next_before_version}
        except NotFound as exc:
            raise DomainError("not_found", "No recorded history for this document version") from exc
        return {"source_kind": args["source_kind"], "source_id": args["source_id"], "current_revision": revision,
                "history_document_id": document_id, **result}

    def _source(self, ctx, kind, source_id, uow):
        if kind != "document":
            return self.resolvers[kind](ctx, source_id, uow)
        saved = uow.connection.execute("SELECT kind FROM documents WHERE id=?", (source_id,)).fetchone()
        if saved and saved["kind"] in self.private_kinds:
            raise DomainError("forbidden", self.private_kinds[saved["kind"]])
        row = self.store.get(ctx, source_id, uow)
        return namespace(row["project_id"]), row["id"], row["revision"]

    def events(self, ctx, args, options, uow):
        self.owner(ctx, uow)
        page = HistoryStore(uow.connection).list_events(ctx.project_id, before_sequence=args.get("before_sequence"),
                                                        limit=args.get("limit", 50))
        return {"source": args.get("source", "core"), "events": [_view(item, EVENT) for item in page.events],
                "next_before_sequence": page.next_before_sequence}
