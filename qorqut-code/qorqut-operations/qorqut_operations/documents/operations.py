"""Notes and the source documents of Context: topics, notes and people. What the host files and publishes from them is its own."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
from pathlib import PurePosixPath
import re
import stat
from uuid import UUID as UUIDValue, uuid5

from qorqut_agentic.behavior.tool_help import text as instruction_text

from qorqut_operations.application import OperationDescriptor
from qorqut_operations.application.plans import (DATE, IDENTITY, PAGE, TEXT, UUID, PlanBuilder, apply_records, page, ref,
                                                 require_revision, rows, schema, utc_clock)
from qorqut_operations.contracts import ExpectedTarget, ResourceRef, canonical_hash, plain
from qorqut_operations.errors import DomainError, require
from qorqut_operations.project_lifecycle import owner_may_act
from qorqut_operations.projects.hierarchy import SUBPROJECTS
from qorqut_operations.records.associations import TASK_IDS, link_new_resource
from qorqut_operations.records.locate import LOCATED, Family, RecordLookup
from qorqut_operations.relationships import create_edge, related_rows
from qorqut_operations.storage.safe_io import read_bytes as read_file_bytes
from qorqut_operations.team_channel import installation_owner_id
from .journal_access import JOURNAL_KINDS, entries, require_owner
from .library import READ_ARGUMENTS, SourceLibrary, identity_presentation
from .materials import MATERIAL_TYPES, TAG, TAGS, classification, matches
from .people import AFFILIATION, CONTACT, affiliation_effect, details, validate_changes
from .project_notes import KIND as PROJECT_NOTE, TARGET, require_project_access, require_target
from .serialization import BODY, HASH, MAX_TEXT_BYTES, SLUG, slugify, split_document
from .store import expected, first_document, public_row

BOOLEAN = {"type": "boolean"}
NOTE_META = schema({
    "title": TEXT, "date": DATE, "pinned": BOOLEAN, "tags": TAGS, "ordubashy_visible": BOOLEAN,
    "statuses": {"type": "object", "maxProperties": 2000, "propertyNames": {"maxLength": 200000},
                 "additionalProperties": {"enum": ["todo", "white", "in_progress", "done", "blocked", "cancelled"]}}})
NOTE_EDITS = {"type": "array", "minItems": 1, "maxItems": 200, "items": schema(
    {"old": {"type": "string", "minLength": 1, "maxLength": 200000}, "new": BODY}, ("old", "new"))}
DATE_PREFIX = re.compile(r"(\d{4}-\d{2}-\d{2})(?=[-_.]|$)")
FOLDER = {"type": "string", "minLength": 1, "maxLength": 256}
FOLDER_SEGMENT = re.compile(r"[a-z0-9._-]+")
FOLDER_DEPTH = 4
IDS = {"type": "array", "items": UUID, "maxItems": 50, "uniqueItems": True}
PERSON = {"name": TEXT, "aka": {"type": "array", "maxItems": 50, "items": TEXT, "uniqueItems": True}, "role": TEXT, "org": TEXT,
          "about": BODY, "notes": BODY, "summary": BODY, "affiliation": AFFILIATION, "contact": CONTACT}
SUMMARY_WORDS = 30
TREE = "context"
INDEX = TREE + "/INDEX.md"
TOPIC_DEPTH = 4
MOVED_FILES = 250
OF_PERSON = "(from_type='person' AND from_id=?) OR (to_type='person' AND to_id=?)"

GLOBAL_NOTE_OPS = frozenset({"notes_list", "notes_get", "notes_create", "notes_update", "notes_delete"})
# Reads that the owner may also use in Global.
GLOBAL_OWNER_CONTEXT = frozenset({"context_upload", "context_people_list", "context_people_get"})
OWNER_SESSION = {"context_people_list", "context_people_get", "context_maps_get"}
NOTE_KINDS = JOURNAL_KINDS | {"agent_note", PROJECT_NOTE}
CONTENT_KINDS = {"content", "context_note"}
CONTEXT_KINDS = CONTENT_KINDS | {"context_topic", "context_person", "context_upload", "context_dump", "context_map", "context", "pillar",
                                 "email_message"}
WANTED_KINDS = {"notes_get": NOTE_KINDS, "notes_update": NOTE_KINDS, "notes_delete": NOTE_KINDS, "content_get": CONTENT_KINDS,
                "content_list": CONTENT_KINDS, "context_people_get": {"context_person"}, "context_people_list": {"context_person"},
                "context_maps_get": {"context_map"}, "context_document_update": CONTEXT_KINDS - {"email_message"}}

READS = {
    "notes_list": ({**PAGE, "agent_id": UUID, TARGET: UUID, "tag": TAG}, ()),
    "notes_get": ({"document_id": UUID}, ("document_id",)),
    "content_list": ({**PAGE, "kind": TEXT, "query": TEXT}, ()),
    "content_get": ({"document_id": UUID}, ("document_id",)),
    "context_list": (READ_ARGUMENTS["context_list"], ()),
    "context_get": (READ_ARGUMENTS["context_get"], ("document_id",)),
    "context_search": (READ_ARGUMENTS["context_search"], ("query",)),
    "context_people_list": ({**PAGE, "query": TEXT}, ()),
    "context_people_get": ({"document_id": IDENTITY}, ("document_id",)),
    "context_maps_get": ({**PAGE, "upload_id": UUID}, ()),
}
MUTATIONS = {
    "notes_create": ({"title": TEXT, "body": BODY, "date": DATE, "pinned": BOOLEAN, "tags": TAGS, "task_ids": TASK_IDS, "folder": FOLDER,
                      TARGET: UUID}, ("title", "body")),
    "notes_register": ({"path": TEXT, "title": TEXT, "date": DATE, "author_id": UUID, TARGET: UUID}, ("path", TARGET)),
    "notes_update": ({"document_id": UUID, "body": BODY, "edits": NOTE_EDITS, "append": BODY, "metadata": NOTE_META,
                      "expected_content_hash": HASH, TARGET: UUID}, ("document_id",)),
    "notes_delete": ({"document_id": UUID, "expected_content_hash": HASH, "restore": BOOLEAN, TARGET: UUID}, ("document_id",)),
    "context_document_update": ({"document_id": UUID, "body": BODY, "expected_content_hash": HASH}, ("document_id", "body")),
    "context_topics_create": ({"parent_id": UUID, "title": TEXT, "slug": SLUG, "about": BODY}, ("title", "slug")),
    "context_topics_move": ({"document_id": UUID, "parent_id": UUID, "slug": SLUG}, ("document_id", "slug")),
    "context_notes_create": ({
        "topic_id": UUID, "title": TEXT, "body": BODY, "people_ids": IDS, "tags": TAGS, "material_type": {"enum": [*MATERIAL_TYPES]},
        "summary": BODY, "part": {"type": "string", "pattern": "^[1-9][0-9]*/[1-9][0-9]*$"}, "also_topic_ids": IDS},
        ("topic_id", "title", "body")),
    "context_notes_move": ({"document_id": UUID, "topic_id": UUID, "expected_content_hash": HASH}, ("document_id", "topic_id")),
    "context_people_create": (PERSON, ("name",)),
    "context_people_update": ({"document_id": UUID, "changes": schema(PERSON), "expected_content_hash": HASH}, ("document_id", "changes")),
    "context_people_affiliation_set": ({"document_id": UUID, "affiliation": AFFILIATION}, ("document_id", "affiliation")),
    "context_people_merge": ({"document_id": UUID, "merge_id": UUID, "merge_revision": {"type": "integer", "minimum": 1}},
                             ("document_id", "merge_id", "merge_revision")),
}
DESCRIPTIONS = {name: instruction_text("operations-" + key) for name, key in {
    "context_list": "browse-scoped-context-metadata-with-pagination-without-loading",
    "context_search": "search-context-with-bounded-excerpts-check-complete-and",
    "context_get": "read-a-context-document-by-id-heading-or",
    "notes_list": "list-your-own-notes-with-target-project-id",
    "notes_delete": "archive-a-note-while-preserving-its-contents-and",
    "notes_create": "create-your-private-note-with-target-project-id",
    "notes_register": "register-an-existing-note-file-under-notes-in",
    "notes_update": "edit-a-note-with-expected-revision-a-project",
    "context_people_affiliation_set": "set-a-person-internal-external-classification-using-current",
    "context_people_update": "edit-person-details-including-contact-email-phone-notes",
}.items()}
# Operations that find the project of their document by its id, each with the read that must be allowed there.
LOCATED_DOCUMENTS = {
    "notes_get": "notes_get", "notes_update": "notes_get", "notes_delete": "notes_get", "content_get": "content_get",
    "context_people_get": "context_people_get", "context_people_update": "context_people_get",
    "context_people_affiliation_set": "context_people_get", "context_people_merge": "context_people_get",
    "context_document_update": "context_get"}


def document_lookups():
    lookups = {read: RecordLookup(Family(
        "documents", "document_id", read, "Note" if read == "notes_get" else "Document", scope_argument=None, global_serves_selected=True,
        named_project=lambda args: args.get(TARGET))) for read in {*LOCATED_DOCUMENTS.values()}}
    return {operation: lookups[read] for operation, read in LOCATED_DOCUMENTS.items()}


def append_plan(builder, plan, operation):
    """Makes ``plan`` a part of the plan being built; its changes keep the policy of ``operation``."""
    for target in plan.expected_targets:
        require(builder.targets.setdefault(target.resource, target) == target, "Compound operation snapshots disagree", "invalid_plan")
    builder.changes += [replace(change, operation_name=change.operation_name or operation) for change in plan.changes]
    for collected, name in ((builder.previews, "changes"), (builder.resources, "resources"), (builder.effects, "effects")):
        collected += plan.preview[name]


def project_namespace(ctx, args):
    return "project:" + ctx.project_id if ctx.project_id else "global"


def own_namespace(ctx, args):
    if args.get(TARGET):
        return "project:" + args[TARGET]
    return "agent:" + ctx.agent_id if ctx.agent_id else project_namespace(ctx, args)


def note_folder(args):
    segments = args["folder"].split("/") if args.get("folder") is not None else []
    require(len(segments) <= FOLDER_DEPTH and all(map(FOLDER_SEGMENT.fullmatch, segments)) and not {".", ".."} & {*segments},
            "folder must be a relative path of one to four [a-z0-9._-] segments under notes/")
    return "/".join(["notes", *segments])


def note_recency(row):
    """By the date that a note carries, so that one registered late does not displace newer ones from a page."""
    noted = (row.get("metadata_json") or {}).get("date")
    return noted if isinstance(noted, str) and noted else str(row.get("created_at") or ""), row["id"]


def folder_of(row):
    return PurePosixPath(row["path"]).parent


def topic(identity):
    return {"type": "topic", "id": identity}


def material(identity):
    return {"type": "material", "id": identity}


def _filed(row):
    """Whether the index lists the document."""
    return row.get("path", "").startswith(TREE + "/") and row["path"] != INDEX


def _words(value, limit=None):
    return " ".join(str(value).split())[:limit]


def _inventory(documents):
    """The text of the generated index."""
    def listed(*kinds):
        return sorted((row for row in documents if row.get("kind") in kinds), key=lambda row: row["path"])

    def link(title, path, file=""):
        return f"- [{title}]({PurePosixPath(path).relative_to(TREE)}{file})"

    lines = ["# Context Index", "", "File inventory. Query relationships for logical membership and hierarchy.", ""]
    if pillars := listed("context", "pillar"):
        lines += ["## Pillars", "", *(link(PurePosixPath(row["path"]).name, row["path"]) for row in pillars), ""]
    lines += ["## Topics", ""]
    for row in listed("context_topic"):
        metadata, folder = row.get("metadata_json", {}), folder_of(row)
        lines.append(f"{link(_words(metadata.get('title', folder.name)), folder, '/_topic.md')}: {_words(metadata.get('about', ''), 160)}")
    if lines[-1] == "":
        lines.append("- No topics")
    if people := listed("context_person"):
        lines += ["", "## People", ""]
        lines += [link(_words(row.get("metadata_json", {}).get("name", PurePosixPath(row["path"]).stem)), row["path"]) for row in people]
    return "\n".join([*lines, "", f"## Inbox: {len(listed('context_upload'))} uploads waiting\n"])


class DocumentSources:
    """``present(view, row, ctx, uow)`` adds to a document that is read without the library what the host has published about it.
    ``item_resolver`` is the host's for ``link_new_resource``."""

    def __init__(self, store, library, *, clock=utc_clock, present=identity_presentation, item_resolver=None):
        if not callable(present):
            raise TypeError("The document sources need a callable present")
        if not isinstance(library, SourceLibrary) or library.store is not store:
            raise TypeError("The document sources read through the library over their own store")
        self.store, self.library, self.clock, self.present, self.item_resolver = store, library, clock, present, item_resolver
        self.descriptors = self._descriptors()

    def register_targets(self, application):
        application.register_target_resolver("managed_document_files", self.store.resolve_snapshot)
        application.register_target_resolver("document_index_sources", self.index_snapshot)

    def register(self, registry, application):
        self.register_targets(application)
        application.document_library = self.library  # for ``excerpt`` in the writes of other services
        for descriptor in self.descriptors.values():
            registry.register(descriptor)

    def _descriptors(self):
        found, lookups = {}, document_lookups()
        for name, (properties, required) in {**READS, **MUTATIONS}.items():
            notes, library = name in GLOBAL_NOTE_OPS, name in READ_ARGUMENTS
            shared = library or name in GLOBAL_OWNER_CONTEXT
            common = {
                "scope_kinds": {"project", "agent_workspace", "global"} if notes else {"project", "global"} if shared else {"project"},
                "resolve_namespace": own_namespace if notes else project_namespace if shared else None,
                "global_capability": "read_global_context" if notes or shared else None, "locate_scope": lookups.get(name),
                "exposure": frozenset({"dashboard", "worker", *(() if name.startswith("context_") and not library else ("mcp",))})}
            if name in READS:
                found[name] = OperationDescriptor(
                    name, schema(properties, required), effect_kind="read", supports_signoff=False, owner_session=name in OWNER_SESSION,
                    description=DESCRIPTIONS.get(name, "") + (LOCATED if name in lookups else ""),
                    read=lambda ctx, args, options, uow, op=name: self.read(op, ctx, args, uow), **common)
            else:
                found[name] = self.mutation_descriptor(
                    name, properties, required, apply=self.apply, validate_targets=self.validate_targets,
                    prepare=lambda ctx, args, options, uow, op=name: self.prepare(op, ctx, args, options, uow), **common)
        return found

    @staticmethod
    def mutation_descriptor(name, properties, required, *, prepare, apply, validate_targets, scope_kinds, resolve_namespace,
                            global_capability, exposure, owner_only=False, description=None, locate_scope=None):
        description = DESCRIPTIONS.get(name, "") if description is None else description
        return OperationDescriptor(
            name, schema({**properties, "rationale": TEXT}, required), effect_kind="compound", prepare=prepare, apply=apply,
            validate_targets=validate_targets, scope_kinds=scope_kinds, resolve_namespace=resolve_namespace,
            global_capability=global_capability, exposure=exposure, owner_only=owner_only, locate_scope=locate_scope,
            description=description + (LOCATED if locate_scope else ""))

    def active_agent(self, ctx, uow, identity=None, *, write=False):
        """The profile of an agent, by default the caller."""
        identity = identity or ctx.agent_id
        require(identity is not None, "An agent selector is required for a plan")
        profile = uow.repository("agent_profiles").get(identity)
        require(profile is not None and profile["status"] == "active", "Active teammate not found", "not_found")
        require(not write or ctx.principal_kind != "agent" or identity == ctx.agent_id,
                "Agents can edit only their own documents", "forbidden")
        return profile

    @staticmethod
    def check_global_notes(operation, ctx, args, uow, operations=GLOBAL_NOTE_OPS):
        if operation not in operations or ctx.project_id is not None or ctx.agent_id:
            return
        require(ctx.principal_kind == "human" and installation_owner_id(uow) == ctx.principal_id,
                "Global notes belong to the installation owner", "forbidden")
        require(not any(args.get(name) for name in ("agent_id", "target_agent_id", "task_ids")),
                "Global notes do not have project or agent associations")

    @staticmethod
    def note_target(ctx, args, row):
        if row["kind"] == PROJECT_NOTE:
            require_target(ctx, args, row["project_id"])
        else:
            require(TARGET not in args, "target_project_id applies only to project-owned notes")

    def builder(self, operation, ctx, args, *, namespace=None):
        if namespace is None and operation.startswith("notes_"):
            namespace = own_namespace(ctx, args)
        elif namespace is None:
            namespace = "global" if ctx.project_id is None and operation.startswith("context_") else "project:" + ctx.project_id
        scope = {"kind": "project", "project_id": ctx.project_id}
        if namespace == "global":
            scope = {"kind": "global"}
        elif namespace.startswith("agent:"):
            scope = {"kind": "agent_workspace", "agent_id": ctx.agent_id}
        return PlanBuilder(ctx, operation, args, operation.replace("_", " ").title(), clock=self.clock, namespace=namespace,
                           affected_scope=scope)

    def finalize(self, builder, uow, operation, args):
        """Relates the new documents of a project to their Tasks, brings the index up to date and builds the plan."""
        project_id, task_ids = builder.ctx.project_id, args.get("task_ids", ())
        if project_id is not None and operation in ("notes_create", "notes_upload", "context_upload"):
            for change in tuple(builder.changes):
                resource = change.resource
                if (resource.resource_type, change.action) != ("documents", "insert"):
                    continue
                require(resource.project_id == project_id or not task_ids, "Tasks relate documents in their own project", "forbidden")
                if change.values["kind"] in ("project_note", "agent_note", "context_upload", PROJECT_NOTE):
                    link_new_resource(builder, uow, "documents", resource.resource_id, task_ids, item_resolver=self.item_resolver,
                                      inherit_from=args.get("document_id") if operation == "notes_upload" else None)
        self.add_indexes(builder, uow)
        return builder.build()

    def _body(self, row, uow):
        return split_document(self.store.read_bytes(row, uow))[1]

    def note_update_body(self, args, row, uow):
        """``args`` with the whole new ``body`` in place of ``edits`` or ``append``."""
        require(sum(name in args for name in ("body", "edits", "append")) <= 1, "notes_update takes one of body, edits or append")
        if "edits" not in args and "append" not in args:
            return args
        body = self._body(row, uow)
        for index, edit in enumerate(args.get("edits", ())):
            if (found := body.count(edit["old"])) != 1:
                raise DomainError("validation_error",
                                  f"edits[{index}].old occurs {found} times in the current body; exactly one is required")
            body = body.replace(edit["old"], edit["new"])
        if "append" in args:
            body += ("\n" if body and not body.endswith("\n") else "") + args["append"]
        return {**{name: value for name, value in args.items() if name not in ("edits", "append")}, "body": body}

    def edit_document(self, builder, uow, row, args, options, *, namespace):
        """Plans the archival of a document by an operation that ends in ``delete`` (with ``restore`` its return), else its new
        ``body`` and the fields that ``changes`` or ``metadata`` give."""
        if builder.operation.endswith("delete"):
            restore = args.get("restore") is True
            require(not restore or row["archived"], "This note is not archived", "invalid_transition")
            self.store.archive(builder, uow, row, namespace=namespace, archived=not restore, **expected(args, options))
            return
        kind, author = row["kind"], builder.ctx.principal_id
        edits = args.get("changes", args.get("metadata", {}))
        require("ordubashy_visible" not in edits or kind in JOURNAL_KINDS, "Visibility belongs to owner journal entries only")
        original = self.store.read_bytes(row, uow)
        frontmatter, old_body = split_document(original)
        metadata, body = {**row["metadata_json"], **frontmatter}, args.get("body", edits.get("body", old_body))
        # Without any change, an entry of the older kind only gets the current kind and keeps its bytes.
        migrating = kind == "journal" and not edits and "body" not in args
        if not migrating:
            metadata.update({name: value for name, value in edits.items() if name != "body"}, updated=builder.at)
        if body != old_body:
            metadata["content_owner"] = author
        if "summary" in edits:
            metadata["summary_owner"] = author
        if kind == PROJECT_NOTE:
            metadata["author_id"] = row["metadata_json"].get("author_id")  # whatever the file says
        self.store.write(builder, uow, kind="project_note" if kind == "journal" else kind, before=row, body=body, metadata=metadata,
                         data=original if migrating else None, project_id=row["project_id"], namespace=namespace,
                         **expected(args, options))

    @staticmethod
    def _check_note_scope(operation, ctx, row):
        shared = row["kind"] == "global_note"
        if (operation in GLOBAL_NOTE_OPS and (shared or ctx.project_id is None and not ctx.agent_id)
                and (row["kind"] not in JOURNAL_KINDS | {"agent_note"} or ctx.agent_id or shared and ctx.project_id is not None)):
            raise DomainError("not_found", "Note is outside the selected scope")

    def read(self, operation, ctx, args, uow):
        self.check_global_notes(operation, ctx, args, uow)
        if operation in READ_ARGUMENTS and (ctx.source == "mcp" or "scope" in args):
            return self.library.read(operation, ctx, args, uow)

        def shown(row):
            return self.present(self.store.view(row, uow), row, ctx, uow)

        if "document_id" in args:
            row = self.store.get(ctx, args["document_id"], uow, kinds=WANTED_KINDS.get(operation))
            self._check_note_scope(operation, ctx, row)
            require(not operation.startswith("context_") or row["kind"] in CONTEXT_KINDS, "Not a registered context document")
            return {"document": shown(row)}
        if operation == "notes_list":
            found = self._listed_notes(ctx, args, uow)
            if "tag" in args:
                found = [row for row in found if args["tag"] in row["metadata_json"].get("tags", [])]
        else:
            found = [row for row in self.store.collection(ctx, uow, kinds=WANTED_KINDS.get(operation, CONTEXT_KINDS))
                     if matches(classification(row), args)]
        if args.get("topic_id"):
            identity = self.store.get(ctx, args["topic_id"], uow, kinds={"context_topic"})["id"]
            found = [row for row in found if identity in row["metadata_json"].get("topic_ids", [])]
        for name in ("type", "applies", "kind", "pinned", "upload_id"):
            if name in args:
                of_row = name == "kind" and operation == "context_list"
                found = [row for row in found if (row if of_row else row["metadata_json"]).get(name) == args[name]]
        if args.get("query"):
            needle = args["query"].casefold()
            found = [row for row in found if needle in f"{row['metadata_json']} {self.store.view(row, uow)['body']}".casefold()]
        selected, cursor = page(found, args, ctx.project_id, operation, **({"key": note_recency} if operation == "notes_list" else {}))
        return {"items": [shown(row) for row in selected], "next_cursor": cursor}

    def _listed_notes(self, ctx, args, uow):
        project_id, agent_id = ctx.project_id, args.get("agent_id", ctx.agent_id)
        if TARGET in args:
            require(not args.get("agent_id"), "target_project_id lists project notes; omit agent_id")
            require(project_id is not None, "Select the project whose notes to list", "scope_required")
            require(args[TARGET] == project_id, "target_project_id differs from the selected project", "forbidden")
            return self.store.collection(ctx, uow, kinds={PROJECT_NOTE})
        if not agent_id:
            require(not project_id, "Project notes require target_project_id")
            require_owner(ctx, uow)
            return entries(uow)
        self.active_agent(ctx, uow, agent_id)
        if project_id is None:
            return [row for row in self.store.collection(ctx, uow, kinds=JOURNAL_KINDS | {"agent_note"}) if row["owning_agent_id"] == agent_id]
        # The notes of an agent are Global; they only name the project that they are about.
        return [row for row in rows(uow, "documents", None)
                if row["kind"] == "agent_note" and row["owning_agent_id"] == agent_id and not row["archived"]
                and row["metadata_json"].get("related_project_id") == project_id]

    def prepare(self, operation, ctx, args, options, uow):
        self.check_global_notes(operation, ctx, args, uow)
        builder = self.builder(operation, ctx, args)
        require(operation in MUTATIONS, "Document operation is not implemented", "operation_unavailable")
        return getattr(self, "_" + operation)(builder, uow, args, options) or self.finalize(builder, uow, operation, args)

    # One handler for each of MUTATIONS. What it returns, if anything, is the finished plan.

    def _notes_create(self, builder, uow, args, options):
        ctx, today, project_id = builder.ctx, builder.at[:10], None
        if TARGET in args:
            project_id = require_target(ctx, args, ctx.project_id)
            require(not args.get("target_agent_id"), "Project-owned notes have no agent owner")
            kind, naming = PROJECT_NOTE, {}
            metadata = {"title": args["title"], "date": args.get("date", today), "author_id": ctx.principal_id,
                        "pinned": bool(args.get("pinned", False)), **({"tags": args["tags"]} if "tags" in args else {})}
        else:
            require(not ctx.agent_id, "Agents no longer create private notes; use a project note with target_project_id", "forbidden")
            require_owner(ctx, uow)
            require(ctx.project_id is None, "Create personal entries in the Global journal", "scope_required")
            kind, naming = "global_note", {"namespace": "global"}
            metadata = {**{name: value for name, value in args.items() if name not in ("body", "rationale", "task_ids", "folder")},
                        "created": builder.at, "updated": builder.at, "by": ctx.principal_id, "ordubashy_visible": True,
                        "date": args.get("date", today)}
        path = self.store.free_path(uow, project_id, note_folder(args), f"{today}-{slugify(args['title'])}", builder=builder)
        self.store.write(builder, uow, kind=kind, path=path, body=args["body"], metadata=metadata, project_id=project_id, **naming)

    def _notes_register(self, builder, uow, args, options):
        """Registers a file where it is. What the call does not give comes from the file, and only then from its name or age."""
        project_id, path = require_target(builder.ctx, args, builder.ctx.project_id), args["path"]
        relative = PurePosixPath(path)
        require(path == str(relative) and not relative.is_absolute(), "Note path must be a normalized relative path")
        require(SUBPROJECTS not in relative.parts, "Note path cannot sit inside a nested subproject folder")
        require(len(relative.parts) > 1 and relative.parts[0] == "notes", "Note path must sit under the project's notes folder")
        require(relative.name.endswith(".md"), "Note path must name a Markdown file")
        file = self.store.resolve_unregistered(uow, project_id, path)
        try:
            info = file.stat()
            if not stat.S_ISREG(info.st_mode):
                raise FileNotFoundError
            observed = read_file_bytes(file, limit=MAX_TEXT_BYTES)
        except FileNotFoundError:
            raise DomainError("not_found", "No note file exists at that path") from None
        except DomainError as exc:
            if exc.code != "invalid_configuration":
                raise
            raise DomainError("validation_error", "Note file exceeds the text size limit") from None
        frontmatter, body = split_document(observed)
        headings = (line[2:].strip()[:2000] for line in body.splitlines() if line.startswith("# "))
        title = args.get("title") or frontmatter.get("title") or next(filter(None, headings), relative.stem)
        noted = args.get("date") or frontmatter.get("date")
        if not noted:
            noted = datetime.fromtimestamp(info.st_mtime, timezone.utc).date().isoformat()
            if prefix := DATE_PREFIX.match(relative.name):
                try:
                    datetime.strptime(prefix[1], "%Y-%m-%d")
                    noted = prefix[1]
                except ValueError:
                    pass
        taken = uow.connection.execute("SELECT 1 FROM documents WHERE path=? AND (namespace=? OR project_id=?)",
                                       (path, project_id, project_id))
        require(taken.fetchone() is None, "A registered document already occupies that path", "conflict")
        metadata = {"title": title, "date": noted, "registered_from_file": True, "registered_by": builder.ctx.principal_id}
        if args.get("author_id"):
            metadata["author_id"] = args["author_id"]
        self.store.adopt(builder, uow, kind=PROJECT_NOTE, path=path, project_id=project_id, metadata=metadata, body_bytes_observed=observed)

    def _edit(self, builder, uow, args, options):
        ctx, operation = builder.ctx, builder.operation
        row = self.store.get(ctx, args["document_id"], uow, kinds=WANTED_KINDS[operation], write=True)
        self.note_target(ctx, args, row)
        self._check_note_scope(operation, ctx, row)
        require(operation != "context_document_update" or row["project_id"] == ctx.project_id,
                "Shared project context must belong to the selected project", "forbidden")
        if operation == "notes_update":
            args = self.note_update_body(args, row, uow)
        self.edit_document(builder, uow, row, args, options, namespace=builder.namespace if row["project_id"] is None else None)

    _notes_update = _notes_delete = _context_document_update = _edit

    def _document(self, builder, identity, uow, kind, *, expect=False):
        """The document, on whose revision the plan also depends with ``expect``."""
        row = self.store.get(builder.ctx, identity, uow, kinds={kind})
        if expect:
            builder.expect(ref("documents", row["id"], builder.ctx.project_id), row)
        return row

    def _parent(self, builder, args, uow):
        return self._document(builder, args["parent_id"], uow, "context_topic", expect=True) if args.get("parent_id") else None

    def _context_topics_create(self, builder, uow, args, options):
        parent, title, about = self._parent(builder, args, uow), args["title"], args.get("about", "")
        folder = (folder_of(parent) if parent else PurePosixPath(TREE)) / args["slug"]
        require(len(folder.parts) - 1 <= TOPIC_DEPTH, "Topic exceeds the existing tree depth limit")
        path = f"{folder}/_topic.md"
        require(not any(row["path"] == path for row in self.store.collection(builder.ctx, uow)), "Topic already exists", "conflict")
        identity = self.store.write(
            builder, uow, kind="context_topic", path=path, body=f"# {title}\n\n{about}\n\n## Summary\n",
            metadata={"title": title, "tree": TREE, "topic": str(folder.relative_to(TREE)), "about": about})
        if parent:
            create_edge(builder, topic(identity), topic(parent["id"]), "part_of")

    def _context_topics_move(self, builder, uow, args, options):
        ctx, row = builder.ctx, self._document(builder, args["document_id"], uow, "context_topic")
        require_revision(row, options.expected_revision)
        parent, old = self._parent(builder, args, uow), folder_of(row)
        target = (folder_of(parent) if parent else PurePosixPath(TREE)) / args["slug"]
        require(not target.is_relative_to(old), "Topic cannot move into itself or a descendant")
        found = [item for item in self.store.collection(ctx, uow) if PurePosixPath(item["path"]).is_relative_to(old)]
        require(len(found) <= MOVED_FILES, f"Topic move exceeds {MOVED_FILES} registered files", "result_too_large")
        for item in found:
            require(item["kind"] in CONTENT_KINDS | {"context_topic"},
                    "Topic moves cannot relocate protected instructions or unrelated authored files", "forbidden")
            path = target / PurePosixPath(item["path"]).relative_to(old)
            require(len(path.parts) - 2 <= TOPIC_DEPTH, "Moved topic exceeds tree depth")
            self.store.write(builder, uow, kind=item["kind"], before=item, path=str(path), expected_revision=item["revision"],
                             metadata={**item["metadata_json"], "topic": str(path.parent.relative_to(TREE))})
        self._put_in_topic(builder, uow, topic(row["id"]), parent)

    @staticmethod
    def _put_in_topic(builder, uow, item, parent):
        """Makes ``parent`` the only topic that the item is part of."""
        wanted = {parent["id"]} if parent else set()
        for edge in related_rows(uow, builder.ctx.project_id, source=item, role="part_of"):
            if edge["to_type"] == "topic" and edge["to_id"] not in wanted:
                builder.record("relationships", edge["id"], edge, {}, action="delete")
            elif edge["to_type"] == "topic":
                parent = None
        if parent:
            create_edge(builder, item, topic(parent["id"]), "part_of")

    def _context_notes_create(self, builder, uow, args, options):
        ctx, today = builder.ctx, builder.at[:10]
        parent = self._document(builder, args["topic_id"], uow, "context_topic", expect=True)
        people, others = args.get("people_ids", []), args.get("also_topic_ids", [])
        for identity in people:
            self._document(builder, identity, uow, "context_person", expect=True)
        require(len(args.get("summary", "").split()) <= SUMMARY_WORDS, f"Context note summaries are limited to {SUMMARY_WORDS} words")
        if args.get("part"):
            number, total = map(int, args["part"].split("/"))
            require(number <= total, "Note part cannot exceed its total")
        for identity in others:
            self._document(builder, identity, uow, "context_topic", expect=True)
        metadata = {name: value for name, value in args.items() if name in ("title", "tags", "summary", "part", "material_type")}
        metadata.update(tree=TREE, date=today, by=ctx.principal_id)
        path = self.store.free_path(uow, ctx.project_id, folder_of(parent), f"{today}-{slugify(args['title'])}", builder=builder)
        note = material(self.store.write(builder, uow, kind="context_note", path=path, body=args["body"], metadata=metadata))
        create_edge(builder, note, topic(parent["id"]), "part_of")
        for identity in dict.fromkeys(people):
            create_edge(builder, note, {"type": "person", "id": identity}, "mentions")
        for identity in others:
            create_edge(builder, note, topic(identity), "concerns")

    def _context_notes_move(self, builder, uow, args, options):
        row = self._document(builder, args["document_id"], uow, "context_note")
        parent = self._document(builder, args["topic_id"], uow, "context_topic", expect=True)
        path = self.store.free_path(uow, builder.ctx.project_id, folder_of(parent), PurePosixPath(row["path"]).stem, builder=builder)
        self.store.write(builder, uow, kind=row["kind"], before=row, path=path, **expected(args, options))
        self._put_in_topic(builder, uow, material(row["id"]), parent)

    def _context_people_create(self, builder, uow, args, options):
        validate_changes(args)
        name = args["name"].strip()
        require(name, "Person name cannot be blank")
        path = self.store.free_path(uow, builder.ctx.project_id, TREE + "/_people", slugify(name), builder=builder)
        metadata = {**{field: value for field, value in args.items() if field in PERSON}, "person_slug": PurePosixPath(path).stem,
                    "title": name, "tree": TREE}
        metadata.setdefault("affiliation", "external")
        if "summary" in args:
            metadata["summary_owner"] = builder.ctx.principal_id
        self.store.write(builder, uow, kind="context_person", path=path, metadata=metadata, body=args.get("notes", ""))

    def _context_people_affiliation_set(self, builder, uow, args, options):
        return self._context_people_update(
            builder, uow, {"document_id": args["document_id"], "changes": {"affiliation": args["affiliation"]}}, options)

    def _context_people_update(self, builder, uow, args, options):
        """``document_id`` can also be the owner, whose details the project keeps in a record of its own."""
        ctx, changes = builder.ctx, args["changes"]
        validate_changes(changes)

        def merged(row, stored, **scope):
            contact = {"contact": {**details(row, uow, **scope)["contact"], **changes["contact"]}} if "contact" in changes else {}
            return {**stored, **changes, **contact}

        human = uow.repository("principals").get(args["document_id"])
        if human and human["kind"] == "human" and owner_may_act(uow.connection, human["id"], ctx.project_id):
            stored = uow.repository("project_person_details", project_id=ctx.project_id).get(human["id"])
            if changes.keys() - {"affiliation", "contact", "summary"}:
                raise DomainError("validation_error", "Human account details support affiliation, contact and summary only")
            require_revision(stored, options.expected_revision)
            values = {**({} if stored else {"principal_id": human["id"]}),
                      "details_json": merged(human, (stored or {}).get("details_json", {}), project_id=ctx.project_id)}
            resource = builder.record("project_person_details", human["id"], stored, values, label=human["display_name"])
            if "affiliation" in changes:
                affiliation_effect(builder, resource)
            return builder.build()
        row = self._document(builder, args["document_id"], uow, "context_person")
        owned = {owner: ctx.principal_id for field, owner in (("notes", "content_owner"), ("summary", "summary_owner")) if field in changes}
        self.store.write(builder, uow, kind=row["kind"], before=row, metadata={**merged(row, row["metadata_json"]), **owned},
                         body=changes.get("notes"), **expected(args, options))

    @staticmethod
    def _references(uow, project_id, person_id):
        return rows(uow, "relationships", project_id, where=OF_PERSON, parameters=(person_id, person_id))

    def _context_people_merge(self, builder, uow, args, options):
        keep, drop = (self._document(builder, args[name], uow, "context_person") for name in ("document_id", "merge_id"))
        require(keep["id"] != drop["id"], "Cannot merge a person with itself")
        require_revision(keep, options.expected_revision)
        require_revision(drop, args["merge_revision"], argument="merge_revision")
        kept, dropped = keep["metadata_json"], drop["metadata_json"]
        body, added = self._body(keep, uow), self._body(drop, uow)
        aliases = dict.fromkeys([*kept.get("aka", []), dropped.get("name", ""), *dropped.get("aka", [])])
        self.store.write(
            builder, uow, kind="context_person", before=keep, expected_revision=keep["revision"],
            body=f"{body.rstrip()}\n\n### Merged From {dropped.get('name', drop['id'])}\n\n{added}",
            metadata={**kept, "aka": [alias for alias in aliases if alias and alias != kept.get("name")],
                      "merged_from": [*kept.get("merged_from", []), {"id": drop["id"], "metadata": dropped}]})
        self.store.archive(builder, uow, drop, expected_revision=drop["revision"])
        for edge in self._references(uow, builder.ctx.project_id, drop["id"]):
            ends = {f"{end}_id": keep["id"] for end in ("from", "to") if (edge[f"{end}_type"], edge[f"{end}_id"]) == ("person", drop["id"])}
            builder.record("relationships", edge["id"], edge, {**ends, "updated_at": builder.at})

    @staticmethod
    def index_snapshot(ctx, resource, uow):
        require(resource.resource_id == TREE, "Unknown context index tree", "invalid_plan")
        return {"content_hash": canonical_hash(sorted(
            (row["id"], row["revision"]) for row in rows(uow, "documents", resource.project_id) if _filed(row)))}

    def add_indexes(self, builder, uow):
        """Plans the generated index of a project anew when the plan changes a document that it lists."""
        changes = [change for change in builder.changes
                   if change.resource.resource_type == "documents" and change.resource.project_id is not None]
        if not changes:
            return
        project_id = builder.ctx.project_id
        current = {row["id"]: row for row in rows(uow, "documents", project_id)}
        projected, touched = dict(current), False
        for change in changes:
            identity = change.resource.resource_id
            before = current.get(identity, {})
            after = {**before, **plain(change.values)}
            touched = touched or _filed(before) or _filed(after)
            if change.action == "delete":
                projected.pop(identity, None)
            else:
                projected[identity] = after
        if not touched:
            return
        source = ResourceRef("document_index_sources", TREE, project_id)
        builder.targets[source] = ExpectedTarget(source, content_hash=self.index_snapshot(builder.ctx, source, uow)["content_hash"])
        body = _inventory([row for row in projected.values() if _filed(row) and not row.get("archived")])
        existing = next((row for row in current.values() if row["path"] == INDEX), None)
        require(not existing or existing["kind"] == "context_index",
                "Context index must be registered as a generated context_index document", "invalid_configuration")
        self.store.write(builder, uow, kind="context_index", before=existing, path=INDEX, body=body,
                         identity=existing["id"] if existing else str(uuid5(UUIDValue(project_id), "document:" + INDEX)),
                         metadata={"title": "context index", "tree": TREE, "generated": True},
                         expected_revision=existing and existing["revision"])

    def validate_documents(self, ctx, plan, uow):
        """Also for the plans of other operations that write documents."""
        for change in plan.changes:
            resource = change.resource
            if resource.resource_type == "documents":
                kind = change.values.get("kind")
                current = uow.repository("documents", project_id=resource.project_id).get(resource.resource_id)
                if {kind, current and current["kind"]} & JOURNAL_KINDS:
                    require_owner(ctx, uow)
                require_project_access(ctx, current, kind, resource.project_id)

    def validate_targets(self, ctx, plan, uow, *, global_note_operations=GLOBAL_NOTE_OPS):
        self.check_global_notes(plan.operation_name, ctx, plan.arguments, uow, global_note_operations)
        self.validate_documents(ctx, plan, uow)
        if plan.operation_name == "context_people_merge":
            known = {target.resource.resource_id for target in plan.expected_targets if target.resource.resource_type == "relationships"}
            require(all(edge["id"] in known for edge in self._references(uow, ctx.project_id, plan.arguments["merge_id"])),
                    "A new person reference appeared after preparation", "revision_conflict")

    def refresh(self, plan, uow):
        self.library.refresh_managed({change.resource.resource_id for change in plan.changes
                                      if change.resource.resource_type == "documents" and change.action != "policy_effect"}, uow)

    def result(self, ctx, plan, uow):
        documents, deleted = [], []
        for change in plan.changes:
            resource = change.resource
            if resource.resource_type != "documents" or change.action == "policy_effect":
                continue
            if change.action == "delete":
                deleted.append(resource.resource_id)
                continue
            row = uow.repository("documents", project_id=resource.project_id).get(resource.resource_id, required=True)
            # The file receipt makes the row ready only when this transaction ends.
            document = public_row(row, **classification(row), metadata=row["metadata_json"], source_refs=row["source_refs_json"],
                                  agent_id=row["owning_agent_id"], availability="ready")
            if row["kind"] == "agent_note" and (project := self.store.related_project(row, uow)):
                document["related_project"] = project
            documents.append(document)
        visible = [document for document in documents if document["kind"] != "context_index"]
        requested = plan.arguments.get("document_id", plan.arguments.get("upload_id"))
        primary = next((document for document in visible if document["id"] == requested), visible[0] if visible else None)
        return {"document": primary, "documents": documents, "deleted": deleted}

    def apply(self, ctx, plan, uow):
        apply_records(ctx, plan, uow)
        if any(change.resource.resource_type == "project_person_details" for change in plan.changes):
            human = uow.repository("principals").get(plan.arguments["document_id"], required=True)
            return {"person": details(human, uow, project_id=ctx.project_id)}
        self.refresh(plan, uow)
        if plan.operation_name != "notes_register":
            return self.result(ctx, plan, uow)
        row = first_document(ctx, plan, uow)
        return {"document": self.present(self.store.view(row, uow), row, ctx, uow)}
