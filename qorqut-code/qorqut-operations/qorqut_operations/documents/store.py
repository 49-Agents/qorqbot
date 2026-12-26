from __future__ import annotations

from datetime import date
import difflib
import hashlib
import json
from pathlib import PurePosixPath

from qorqut_operations.application.plans import UNSET, ref, require_revision, rows
from qorqut_operations.contracts import (ExpectedTarget, PreparedChange, PreviewResource, ResourceRef, TextPreview,
                                         canonical_bytes, new_id, plain)
from qorqut_operations.errors import DomainError, require
from qorqut_operations.records.vocabulary import document_type
from qorqut_operations.relationships import related_rows
from qorqut_operations.storage.files import RegisteredFileTarget, file_hash, file_values
from qorqut_operations.storage.safe_io import read_bytes as read_file_bytes
from .journal_access import JOURNAL_KINDS, is_owner, require_writer
from .materials import classification
from .people import affiliation_effect, details
from .project_notes import require_project_access
from .serialization import BINARY_KINDS, MAX_TEXT_BYTES, document_bytes, split_document

FILES = "managed_document_files"
# Kinds whose topics and people are relationships; metadata fields that named them before there were any stay in old records.
PROJECTED_KINDS = {"context_topic", "context_note", "context_person", "content"}
LEGACY_FIELDS = {"parent_id", "topic_id", "also", "also_topic_ids", "people"}
NOT_STORED = LEGACY_FIELDS | {"topic_ids", "parent_ids"}


def bare(content_hash):
    return (content_hash or "").removeprefix("sha256:")


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def not_found():
    return DomainError("not_found", "Document not found")


def require_ready(row, noun="Document"):
    require(row["availability"] == "ready", f"{noun} has an unfinished application", "busy", retryable=True)


def projection(row, uow):
    """The metadata of a document with the topics and people that its relationships name."""
    edges = related_rows(uow, row["project_id"], source={"type": document_type(row), "id": row["id"]})

    def ends(kind, *roles):
        return list(dict.fromkeys(edge["to_id"] for edge in edges if edge["to_type"] == kind and edge["role"] in roles))

    parents = ends("topic", "part_of")
    others = [topic for topic in ends("topic", "concerns", "mentions") if topic not in parents]
    return {**{name: value for name, value in row["metadata_json"].items() if name not in LEGACY_FIELDS},
            "topic_ids": parents + others, "parent_ids": parents if row["kind"] == "context_topic" else [],
            "topic_id": parents[0] if parents else None, "also_topic_ids": others, "people": ends("person", "mentions")}


def public_row(row, **more):
    """A row as readers see it, without its own metadata, references and owner, which ``more`` gives under their public names."""
    return {**{name: value for name, value in row.items() if name not in ("metadata_json", "source_refs_json", "owning_agent_id")}, **more}


def expected(args, options):
    return {"expected_revision": options.expected_revision, "expected_content_hash": args.get("expected_content_hash")}


def first_document(ctx, plan, uow):
    """The current row of the first document that the plan changes."""
    identity = next(change.resource.resource_id for change in plan.changes if change.resource.resource_type == "documents")
    return uow.repository("documents", project_id=ctx.project_id).get(identity, required=True)


def _read(path, kind):
    try:
        return read_file_bytes(path, limit=None if kind in BINARY_KINDS else MAX_TEXT_BYTES)
    except DomainError as exc:
        if exc.code != "invalid_configuration":
            raise
        raise DomainError("invalid_document", "Registered text exceeds size limit") from None


def _stored(metadata, row):
    return {name: value for name, value in {**metadata, **classification(row)}.items() if name not in NOT_STORED}


def _decoded(*contents):
    try:
        return [(content or b"").decode() for content in contents]
    except UnicodeDecodeError:
        return None


class DocumentStore:
    """``document_root(project_row_or_none, relative_path)`` is the root that the path of a document is relative to."""

    def __init__(self, database, *, operations_root, document_root):
        if not callable(document_root):
            raise TypeError("The document store needs a bound document_root(project, relative_path)")
        self.database, self.root, self._document_root = database, operations_root, document_root

    def file_ref(self, identity, path, project_id, *, namespace=None):
        return ResourceRef(FILES, canonical_bytes({"document_id": identity, "path": path}).decode(), project_id, namespace)

    def _file_target(self, resource, uow):
        require(resource.resource_type == FILES, "Not a managed document file", "invalid_plan")
        try:
            named = json.loads(resource.resource_id)
            if set(named) != {"document_id", "path"} or not all(isinstance(value, str) and value for value in named.values()):
                raise ValueError
        except (ValueError, TypeError) as exc:
            raise DomainError("invalid_plan", "Invalid registered document file reference") from exc
        project = resource.project_id and uow.repository("projects").get(resource.project_id, required=True)
        return RegisteredFileTarget(self._document_root(project, named["path"]), named["path"])

    def _path(self, identity, path, project_id, uow):
        return self._file_target(self.file_ref(identity, path, project_id), uow).resolve()

    def _row_path(self, row, uow):
        return self._path(row["id"], row["path"], row["project_id"], uow)

    def resolve_file_target(self, resource):
        with self.database.read() as uow:
            return self._file_target(resource, uow)

    def resolve_snapshot(self, ctx, resource, uow):
        found = file_hash(self._file_target(resource, uow).resolve())
        return None if found is None else {"content_hash": found}

    def resolve_unregistered(self, uow, project_id, path):
        """The checked location of a path that no document has yet."""
        return self._path("new", path, project_id, uow)

    def get(self, ctx, identity, uow, *, kinds=None, write=False):
        row = uow.repository("documents", project_id=ctx.project_id).get(identity)
        if row is None and ctx.project_id is not None:
            row = uow.repository("documents", project_id=None).get(identity)
        elif row is None and is_owner(ctx, uow):
            saved = uow.connection.execute("SELECT project_id, kind FROM documents WHERE id=?", (identity,)).fetchone()
            if saved and saved["kind"] in JOURNAL_KINDS:
                row = uow.repository("documents", project_id=saved["project_id"]).get(identity)
        if row is None or row["kind"] == "working_memory":
            raise not_found()
        project_id, journal = row["project_id"], row["kind"] in JOURNAL_KINDS
        if journal and not is_owner(ctx, uow):
            raise not_found()
        if project_id is not None and not (journal and ctx.project_id is None):
            readable = project_id == ctx.project_id and project_id in ctx.allowed_project_ids
        else:
            readable = row["owning_agent_id"] == ctx.agent_id or "read_global_context" in ctx.global_capabilities
        if not readable:
            raise not_found()
        require(kinds is None or row["kind"] in kinds, "Document has a different registered kind")
        require(not write or ctx.principal_kind != "agent" or row["kind"] not in ("plan", "agent_note")
                or row["owning_agent_id"] == ctx.agent_id,
                "Agents can edit only their own plans and notes", "forbidden")
        require_ready(row)
        return row

    def collection(self, ctx, uow, *, kinds=None):
        hidden = {"working_memory"} if is_owner(ctx, uow) else {"working_memory", *JOURNAL_KINDS}
        return [{**row, "metadata_json": projection(row, uow)} if row["kind"] in PROJECTED_KINDS else row
                for row in rows(uow, "documents", ctx.project_id)
                if row["kind"] not in hidden and (kinds is None or row["kind"] in kinds) and not row["archived"]]

    def read_bytes(self, row, uow):
        path = self._row_path(row, uow)
        require(path.is_file(), "Registered document file is missing", "document_unavailable")
        return _read(path, row["kind"])

    @staticmethod
    def related_project(row, uow):
        identity = row.get("metadata_json", {}).get("related_project_id")
        project = uow.repository("projects").get(identity) if identity else None
        return project and {"project_id": project["id"], "project_slug": project["slug"], "project_name": project["name"]}

    def view(self, row, uow, *, include_body=True):
        require_ready(row)
        kind, metadata = row["kind"], plain(row["metadata_json"])
        result = public_row(row, metadata=metadata, source_refs=plain(row["source_refs_json"]), agent_id=row["owning_agent_id"],
                            file_resource=plain(self.file_ref(row["id"], row["path"], row["project_id"])))
        if include_body:
            data = self.read_bytes(row, uow)
            digest = sha256(data)
            result.update(indexed_content_hash=row["content_hash"], content_hash=digest, metadata_stale=bare(row["content_hash"]) != digest)
            if kind not in BINARY_KINDS:
                frontmatter, result["body"] = split_document(data)
                metadata.update(frontmatter)
        if kind == "agent_note" and (project := self.related_project(row, uow)):
            result["related_project"] = project
        if kind in PROJECTED_KINDS:
            metadata = projection({**row, "metadata_json": metadata}, uow)
        material = classification(row)
        result.update(material)
        result["metadata"] = metadata | material | (details(row, uow) if kind == "context_person" else {})
        if row["project_id"] is not None and kind in ("content", "context_note", "email_message"):
            sources = related_rows(uow, row["project_id"], source={"type": "material", "id": row["id"]}, role="extracted_from")
            signoffs = [edge["to_id"] for edge in sources if edge["to_type"] == "signoff"]
            result["signoff_id"] = signoffs[0] if len(signoffs) == 1 else None
        return result

    def _file(self, builder, uow, identity, path, project_id, before, after, *, namespace=None, binary=False):
        """Plans one file from the bytes ``before`` to ``after``; None is no file."""
        resource, digest = self.file_ref(identity, path, project_id, namespace=namespace), None if before is None else sha256(before)
        require(file_hash(self._file_target(resource, uow).resolve()) == digest,
                "Managed document file changed during preparation", "revision_conflict")
        builder.targets[resource] = ExpectedTarget(resource, content_hash=digest, exists=before is not None)
        action, verb = ("delete", "Deletes") if after is None else ("write", "Writes")
        builder.changes.append(PreparedChange("file", resource, action, file_values(after, before_hash=digest)))
        shown, texts = PreviewResource("documents", identity, path), None if binary else _decoded(before, after)
        builder.resources.append(shown)
        if texts is None:
            builder.effects.append(f"{verb} asset {path}: {len(after or b'')} bytes.")
        else:
            lines = [text.splitlines(True) for text in texts]
            builder.previews.append(TextPreview(shown, *texts, "".join(difflib.unified_diff(*lines, fromfile=path, tofile=path))))

    def _record(self, builder, identity, before, kind, path, data, metadata, source_refs, project_id, agent_id=None, created_at=None,
                **naming):
        values = {"kind": kind, "path": path, "content_hash": sha256(data), "metadata_json": metadata, "source_refs_json": source_refs,
                  "updated_at": builder.at}
        if before is None:
            values.update(id=identity, project_id=project_id, namespace=project_id or "global", owning_agent_id=agent_id,
                          availability="ready", created_at=created_at or builder.at)
        builder.record("documents", identity, before, values, project_id=project_id, **naming)
        return identity

    def write(self, builder, uow, *, kind, body=None, metadata=None, data=None, before=None, identity=None, path=None,
              expected_revision=None, expected_content_hash=None, agent_id=None, project_id=UNSET, namespace=None, source_refs=None,
              operation_name=None):
        """Plans a new document, or ``before`` with what is given; ``data`` is the whole file and replaces ``body``."""
        ctx, saved = builder.ctx, before or {}
        stored = saved.get("metadata_json", {})
        if {kind, saved.get("kind")} & JOURNAL_KINDS:
            require_writer(ctx, uow, builder.operation)
        require(saved.get("kind") != "plan" or not stored.get("working_memory_id"), "Legacy plan is frozen", "plan_migrated")
        project_id = ctx.project_id if project_id is UNSET else project_id
        require_project_access(ctx, before, kind, project_id)
        identity, path = identity or saved.get("id") or new_id(), path or saved.get("path")
        require_revision(before, expected_revision)
        if before:
            require_ready(before)
        require(path is not None, "New documents need a trusted generated path", "invalid_plan")
        old = None
        if before:
            old = self.read_bytes(before, uow)
            observed = sha256(old)
            require(expected_content_hash is not None or bare(before["content_hash"]) == observed,
                    "Document was edited outside the service; read it and supply its observed content hash", "revision_conflict")
            require(expected_content_hash is None or bare(expected_content_hash) == observed,
                    "Document changed since it was read", "revision_conflict")
        metadata = plain(stored if metadata is None else metadata)
        if source_refs is None:
            source_refs = saved.get("source_refs_json", [])
        if kind == "context_person" and (
                "affiliation" in builder.arguments.get("changes", builder.arguments)
                or metadata.get("affiliation", "external") != stored.get("affiliation", "external")):
            affiliation_effect(builder, ref("documents", identity, project_id))
        # An edit keeps the classification that the document has.
        metadata = _stored(metadata, before or {"kind": kind, "project_id": project_id, "owning_agent_id": agent_id, "namespace": "global",
                                                "metadata_json": metadata, "source_refs_json": source_refs})
        if data is None:
            if body is None:
                body = split_document(old)[1] if before else ""
            data = document_bytes(metadata, body, frontmatter=kind != "plan")
        filing = {"namespace": namespace, "binary": kind in BINARY_KINDS}
        if before and before["path"] != path:
            self._file(builder, uow, identity, before["path"], project_id, old, None, **filing)
            old = None
        self._file(builder, uow, identity, path, project_id, old, data, **filing)
        return self._record(builder, identity, before, kind, path, data, metadata, source_refs, project_id, agent_id,
                            namespace=namespace, operation_name=operation_name)

    def adopt(self, builder, uow, *, kind, path, project_id, metadata, body_bytes_observed):
        """Plans the registration of a file where it is. Its body stays, and so does each field of its frontmatter that ``metadata``
        does not name. It must still have the bytes from which the caller made ``metadata``. The document counts as created on its
        ``date``."""
        if kind in JOURNAL_KINDS:
            require_writer(builder.ctx, uow, builder.operation)
        require_project_access(builder.ctx, None, kind, project_id)
        identity = new_id()
        file, absent = self._path(identity, path, project_id, uow), DomainError("not_found", "No note file exists at that path")
        if not file.is_file():
            raise absent
        try:
            current = _read(file, kind)
        except FileNotFoundError:
            raise absent from None
        require(current == body_bytes_observed, "Managed document file changed during preparation", "revision_conflict")
        frontmatter, body = split_document(current)
        metadata = {**frontmatter, **plain(metadata)}
        metadata = _stored(metadata, {"kind": kind, "project_id": project_id, "namespace": "global", "metadata_json": metadata})
        framed = document_bytes(metadata, body)
        self._file(builder, uow, identity, path, project_id, current, framed)
        try:
            created_at = date.fromisoformat(metadata["date"]).isoformat() + "T00:00:00Z"
        except (KeyError, TypeError, ValueError):
            created_at = None
        return self._record(builder, identity, None, kind, path, framed, metadata, [], project_id, created_at=created_at)

    def archive(self, builder, uow, row, *, expected_revision, expected_content_hash=None, namespace=None, operation_name=None,
                archived=True):
        if row["kind"] in JOURNAL_KINDS:
            require_writer(builder.ctx, uow, builder.operation)
        require_project_access(builder.ctx, row)
        require_revision(row, expected_revision)
        require(expected_content_hash is None or file_hash(self._row_path(row, uow)) == bare(expected_content_hash),
                "Document changed since it was read", "revision_conflict")
        builder.record("documents", row["id"], row, {"archived": archived, "updated_at": builder.at}, project_id=row["project_id"],
                       namespace=namespace, operation_name=operation_name)

    def free_path(self, uow, project_id, prefix, name, *, suffix=".md", builder=None):
        """The first of ``name``, ``name-2``, ... that no document, file or change of the plan has."""
        taken = {row["path"] for row in rows(uow, "documents", project_id)}
        if builder:
            taken |= {change.values["path"] for change in builder.changes
                      if change.resource.resource_type == "documents" and "path" in change.values}
        for number in range(1, 10001):
            path = str(PurePosixPath(prefix, f"{name}-{number}{suffix}" if number > 1 else name + suffix))
            if not self.resolve_unregistered(uow, project_id, path).exists() and path not in taken:
                return path
        raise DomainError("conflict", "Cannot allocate an unused document path")
