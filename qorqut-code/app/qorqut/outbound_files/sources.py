from __future__ import annotations

from collections.abc import Mapping
from contextlib import closing, contextmanager, suppress
from dataclasses import dataclass, replace
import errno
import hashlib
import os
from pathlib import PurePosixPath, PureWindowsPath
import re
import stat
import unicodedata

from qorqut_agentic.behavior.tool_help import text as instruction_text
from qorqut_operations.application.plans import schema
from qorqut_operations.contracts import DomainError
from qorqut_operations.records.references import Kind, Ref, References
from qorqut_system import anchored_files
from qorqut_system.errors import UnexpectedFileType, UnsupportedSystem

from qorqut.agents.global_scope import reaches_project
from qorqut.composition import locations
from qorqut_operations.documents.project_notes import KIND as PROJECT_NOTE
from qorqut.file_viewer import files

from .validation import BIDI_CONTROLS, invalid, validate_filename, validate_sha256

BINDING_VERSION = 1
MAX_PATH_CHARS = 1024
WORKSPACE_SUBTREES = ("exports", "downloads")
CHUNK = 64 * 1024

UUID_PATTERN = r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
_UUID_SCHEMA = {"type": "string", "pattern": UUID_PATTERN, "minLength": 36, "maxLength": 36}
SOURCE_SCHEMA = {
    "description": instruction_text("media-sources-exactly-one-file-source-a-workspace-file"),
    "oneOf": [
        schema({"type": {"const": "workspace"},
                "path": {"type": "string", "minLength": 1, "maxLength": MAX_PATH_CHARS}}, ("type", "path")),
        schema({"type": {"const": "document"}, "document_id": _UUID_SCHEMA,
                "project_id": {"anyOf": [_UUID_SCHEMA, {"type": "null"}]}}, ("type", "document_id")),
    ],
}
EXPECTED_SHA256_SCHEMA = {"type": "string", "pattern": "^[0-9a-f]{64}$", "minLength": 64, "maxLength": 64,
                          "description": instruction_text("media-sources-the-lowercase-hexadecimal-sha-256-of-the")}

# Registered kind to its reader; a kind outside this table is never sent, whatever else may read it.
READERS = {"asset": "assets_get", "data_upload": "data_uploads_get", "agent_note": "notes_get", PROJECT_NOTE: "notes_get",
           "content": "content_get", "context_note": "content_get"}
_READER_ARGUMENT = {"assets_get": "asset_id", "data_uploads_get": "upload_id"}  # else document_id
_SCOPE_KEYS = {"global": {"kind"}, "project": {"kind", "project_id"}}
_COMMON_KEYS = {"version", "type", "principal_id", "scope"}
_BINDING_KEYS = {"workspace": _COMMON_KEYS | {"workspace", "workspace_root", "path"},
                 "document": _COMMON_KEYS | {"document_id", "document_kind", "reader"}}


def complete_document_source(application, ctx, arguments, uow):
    """Adds the document's own ``project_id`` to a document source that names none, when the caller can read it
    there; otherwise ``arguments`` as given, which means Global."""
    source = arguments.get("source") if isinstance(arguments, Mapping) else None
    if not isinstance(source, Mapping) or source.get("type") != "document" or "project_id" in source:
        return arguments
    identity = source.get("document_id")
    if not isinstance(identity, str):
        return arguments
    row = uow.connection.execute("SELECT kind FROM documents WHERE id=?", (identity,)).fetchone()
    if row is None or (reader := READERS.get(row["kind"])) is None:
        return arguments
    complete = References(Ref(("source",), kind="document", id_key="document_id", absent="keep"),
                          kinds={"document": Kind("documents", reader, scope_stated=False)})
    return complete(application, ctx, arguments, uow)


def _changed(message="The authorized source no longer matches its binding"):
    return DomainError("source_changed", message)


def _unrecognized():
    return invalid("The source binding is not recognized", "binding")


def _unsupported_open():
    return DomainError("source_unsupported",
                       "This system cannot safely open an outbound file without following symbolic links")


def validate_expected_sha256(value):
    return validate_sha256(value, "expected_sha256")


def _is_uuid(value):
    return isinstance(value, str) and re.fullmatch(UUID_PATTERN, value) is not None


def _canonical_absolute(value):
    if not isinstance(value, str) or "\0" in value:
        return False
    first, *rest = value.split("/")
    return not first and bool(rest) and not {"", ".", ".."} & set(rest)


def _valid_workspace_root(value):
    if not isinstance(value, str) or "\0" in value or value.startswith("/"):
        return _canonical_absolute(value)
    # A drive path is a binding's root only where the anchored opener does not exist.
    root = PureWindowsPath(value)
    return (root.is_absolute() and len(root.parts) > 1 and ".." not in root.parts and str(root) == value
            and not anchored_files.supported())


def normalize_workspace_path(path):
    def refused(message):
        return invalid(message, "source.path")

    if not isinstance(path, str) or not path:
        raise refused("A workspace path is required")
    if len(path) > MAX_PATH_CHARS:
        raise refused("The workspace path is too long")
    try:
        path.encode("utf-8")
    except UnicodeEncodeError:
        raise refused("The workspace path must be valid Unicode text") from None
    segments = path.split("/")
    name = segments[-1]
    if path.startswith("/") or "\\" in path:
        problem = "Give a relative POSIX path below your workspace"
    elif any(unicodedata.category(char) in {"Cc", "Cs", "Zl", "Zp"} for char in path):
        problem = "The workspace path contains a control character"
    elif {"", ".", ".."} & set(segments):
        problem = "The workspace path may not contain empty, '.' or '..' segments"
    elif any(segment.startswith(".") for segment in segments):
        problem = "The workspace path may not name a hidden or internal file"
    elif any(len(segment.encode("utf-8")) > 255 for segment in segments):
        problem = "A workspace path segment exceeds 255 UTF-8 bytes"
    elif len(segments) < 2 or segments[0] not in WORKSPACE_SUBTREES:
        problem = "Only files below exports/ and downloads/ of your workspace can be sent"
    elif name != name.strip() or BIDI_CONTROLS & set(name):
        problem = "The workspace file name may not have surrounding whitespace or bidirectional controls"
    else:
        validate_filename(name)
        return path
    raise refused(problem)


def parse_source(value):
    if not isinstance(value, Mapping):
        raise invalid("source must be an object", "source")
    kind = value.get("type")
    if kind not in ("workspace", "document"):
        raise invalid("source.type must be workspace or document", "source.type")
    keys = {"type", "path"} if kind == "workspace" else {"type", "document_id"} | ({"project_id"} & set(value))
    if set(value) != keys:
        problems = "".join(f"; {label}: {', '.join(str(key)[:40] for key in found)}" for label, found in
                           (("unexpected", sorted(set(value) - keys)), ("missing", sorted(keys - set(value)))) if found)
        raise invalid(f"source takes exactly {', '.join(sorted(keys))}{problems}", "source")
    if kind == "workspace":
        return {"type": kind, "path": normalize_workspace_path(value["path"])}
    document_id, project_id = value["document_id"], value.get("project_id")
    if not _is_uuid(document_id):
        raise invalid("document_id must be a lowercase UUID", "source.document_id")
    if project_id is not None and not _is_uuid(project_id):
        raise invalid("project_id must be a lowercase UUID, or null for Global", "source.project_id")
    return {"type": kind, "document_id": document_id, "project_id": project_id}


def _segments(path):
    if not isinstance(path, str) or "\0" in path or "\\" in path or {"", ".", ".."} & set(path.split("/")):
        raise DomainError("invalid_configuration", "The registered document location is unsafe")
    return path.split("/")


@dataclass(frozen=True, eq=False)
class AuthorizedSource:
    kind: str
    root: str
    relative_path: str
    filename: str
    binding: dict


@dataclass(frozen=True)
class SourceCopy:
    size: int
    sha256: str


def _signature(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _describe(mode):
    if stat.S_ISDIR(mode):
        return "a directory"
    special = any(test(mode) for test in (stat.S_ISCHR, stat.S_ISBLK, stat.S_ISFIFO, stat.S_ISSOCK))
    return "a device, pipe or socket" if special else "not a regular file"


def _require_file_checks():
    try:
        anchored_files.require_supported()
    except UnsupportedSystem:
        raise _unsupported_open() from None


def _open_anchored(root, relative_path):
    if not _canonical_absolute(root):
        _require_file_checks()  # an unsupported system is reported as such, also for its native roots
        raise DomainError("invalid_configuration", "The source root must be a canonical absolute path")
    names = [*root.split("/")[1:], *_segments(relative_path)]
    try:
        return anchored_files.open_regular(names)
    except UnsupportedSystem:
        raise _unsupported_open() from None
    except UnexpectedFileType as exc:
        if stat.S_ISLNK(exc.mode):
            raise files.symlink() from None
        raise files.not_regular(_describe(exc.mode)) from None
    except (FileNotFoundError, NotADirectoryError):
        raise files.missing() from None
    except OSError as exc:
        if exc.errno == errno.ENAMETOOLONG:
            raise files.missing() from None
        if exc.errno in {errno.EACCES, errno.EPERM}:
            raise files.unreadable() from None
        raise


class OpenedSource:
    def __init__(self, stream, filename, info):
        self.stream, self.filename, self.size = stream, filename, info.st_size
        self._signature = _signature(info)

    def assert_unchanged(self):
        """For callers that read ``stream`` themselves: call after the last byte."""
        if _signature(os.fstat(self.stream.fileno())) != self._signature:
            raise _changed("The file changed while it was being copied")

    def copy_to(self, sink, *, limit, expected_sha256=None, chunk_size=CHUNK):
        """Writes the whole file to ``sink``, never over ``limit`` bytes; after any error discard what it got."""
        if type(limit) is not int or limit < 1:
            raise ValueError("limit must be a positive byte count")
        if expected_sha256 is not None:
            validate_expected_sha256(expected_sha256)
        if self.size < 1:
            raise DomainError("file_empty", "The file is empty")
        if self.size > limit:
            raise DomainError("file_too_large", f"The file exceeds the {limit:,}-byte limit", details={"limit": limit})
        self.stream.seek(0)
        digest, total = hashlib.sha256(), 0
        # One byte past the opened size is asked for, to notice growth.
        while chunk := self.stream.read(min(chunk_size, self.size + 1 - total)):
            total += len(chunk)
            if total > self.size:
                raise _changed("The file grew while it was being copied")
            digest.update(chunk)
            view = memoryview(chunk)
            while view and (written := sink.write(view)) is not None:
                if written < 1:
                    raise OSError("The copy destination accepted no bytes")
                view = view[written:]
        if total != self.size:
            raise _changed("The file changed while it was being copied")
        self.assert_unchanged()
        actual = digest.hexdigest()
        if expected_sha256 not in (None, actual):
            raise DomainError("checksum_mismatch", "The file does not match expected_sha256",
                              details={"expected_sha256": expected_sha256, "actual_sha256": actual})
        return SourceCopy(total, actual)


class FileSources:
    def __init__(self, runtime):
        self.runtime = runtime
        self.app = runtime.application

    @property
    def paths(self):
        paths = getattr(self.runtime, "paths", None)
        if paths is None:
            raise DomainError("invalid_configuration", "File sources require the explicit instance paths")
        return paths

    @property
    def store(self):
        domains = getattr(self.runtime, "domains", None)
        if domains is None:
            raise DomainError("operation_unavailable", "Registered documents are not available in this configuration")
        return domains.documents.store

    def authorize(self, ctx, source, uow):
        source = parse_source(source)
        ctx = self._caller(ctx, uow)
        if source["type"] == "workspace":
            authorized = self._workspace(ctx, source["path"], uow)
        else:
            authorized = self._document(ctx, source["document_id"], source["project_id"], uow)
        _require_file_checks()  # after the reader's authority, before a connector starts a snapshot
        return authorized

    def recheck(self, ctx, binding, uow):
        binding = self._binding(binding)
        ctx = self._caller(ctx, uow)
        if binding["principal_id"] != ctx.principal_id:
            raise _changed("The source was authorized for a different principal")
        if binding["type"] == "document":
            fresh = self._document(ctx, binding["document_id"], binding["scope"].get("project_id"), uow)
        else:
            fresh = self._workspace(ctx, binding["path"], uow)
            if not anchored_files.supported():
                # A drive root and a POSIX root cannot be compared; every other fact still can.
                foreign = fresh.root.startswith("/") != binding["workspace_root"].startswith("/")
                keys = _BINDING_KEYS["workspace"] - ({"workspace_root"} if foreign else set())
                if any(binding[key] != fresh.binding[key] for key in keys):
                    raise _changed()
                raise _unsupported_open()
        if fresh.binding != binding:
            raise _changed()
        return fresh

    @contextmanager
    def open_source(self, authorized):
        if not isinstance(authorized, AuthorizedSource):
            raise TypeError("open_source needs an AuthorizedSource")
        stream, info = _open_anchored(authorized.root, authorized.relative_path)
        with closing(stream):
            if authorized.kind == "workspace" and info.st_nlink != 1:
                raise DomainError("source_hardlinked", "A workspace file with more than one hard link cannot be sent")
            yield OpenedSource(stream, authorized.filename, info)

    def _caller(self, ctx, uow):
        ctx = self.app.current_context(ctx, uow)
        if ctx.principal_kind != "agent":
            raise DomainError("forbidden", "File sources are limited to the active Global agents themselves")
        return ctx

    @staticmethod
    def _binding(value):
        if not isinstance(value, Mapping) or value.get("version") != BINDING_VERSION:
            raise _unrecognized()
        kind = value.get("type")
        if kind not in ("workspace", "document") or set(value) != _BINDING_KEYS[kind]:
            raise _unrecognized()
        binding = {key: dict(item) if isinstance(item, Mapping) else item for key, item in value.items()}
        scope = binding["scope"]
        if not (isinstance(binding["principal_id"], str) and isinstance(scope, dict)
                and set(scope) == _SCOPE_KEYS.get(scope.get("kind"))
                and (scope["kind"] == "global" or _is_uuid(scope["project_id"]))):
            raise _unrecognized()
        if kind == "workspace":
            normalize_workspace_path(binding["path"])
            if not (isinstance(binding["workspace"], str) and _valid_workspace_root(binding["workspace_root"])):
                raise _unrecognized()
        elif not _is_uuid(binding["document_id"]):
            raise _unrecognized()
        return binding

    def _workspace(self, ctx, path, uow):
        paths = self.paths
        workspace = locations.agent_workspace(paths, ctx.agent_id)
        folder = locations.relative_to_operations(paths, workspace)
        # The file of a registered document is sent only as that document, under its own read rules.
        location = f"{folder}/{path}"
        places = [(None, locations.document_path_at_global(paths, location))]
        places += [(row["id"], locations.document_path_at(paths, row, location))
                   for row in uow.connection.execute("SELECT id, slug FROM projects")]
        for project_id, inside in places:
            if inside is not None and uow.connection.execute(
                    "SELECT 1 FROM documents WHERE project_id IS ? AND path = ?", (project_id, inside)).fetchone():
                raise DomainError("forbidden", "This file is a registered document; send it by its document_id so its "
                                  "read rules apply")
        # The absolute root is bound too: the same folder of another instance is another workspace.
        binding = {"version": BINDING_VERSION, "type": "workspace", "principal_id": ctx.principal_id,
                   "scope": {"kind": "global"}, "workspace": folder, "workspace_root": str(workspace), "path": path}
        name = validate_filename(path.rsplit("/", 1)[-1])
        return AuthorizedSource("workspace", str(workspace), path, name, binding)

    def _document(self, ctx, document_id, project_id, uow):
        if project_id is None:
            scoped = replace(ctx, project_id=None, review_project_id=None)
        elif project_id in ctx.allowed_project_ids and reaches_project(uow.connection, ctx.agent_id, project_id):
            scoped = replace(ctx.select_project(project_id), review_project_id=project_id)
        else:
            raise DomainError("not_found", "The project is unavailable")
        row = self.store.get(scoped, document_id, uow)
        if row["project_id"] != project_id:  # a reference never re-scopes a document
            raise DomainError("not_found", "Document not found")
        kind = row["kind"]
        if (reader := READERS.get(kind)) is None:
            raise DomainError("source_unsupported", f"A {kind} document cannot be sent as a file")
        if row["archived"]:
            raise DomainError("source_archived", "The document is archived")
        try:
            descriptor = self.app.registry.get(reader)
        except DomainError:
            raise DomainError("source_unsupported", f"The {reader} reader is not available") from None
        kinds = descriptor.scope_kinds
        if not (kinds & {"global", "agent_workspace"} if project_id is None else "project" in kinds):
            raise DomainError("source_unsupported", f"The {reader} reader is not available in this scope")
        arguments = {_READER_ARGUMENT.get(reader, "document_id"): document_id}
        self.app.authorize(scoped, descriptor, (), uow, namespace=self.app.namespace(scoped, descriptor, arguments))
        project = None if project_id is None else uow.repository("projects").get(project_id, required=True)
        path = row["path"]
        root = locations.document_root(self.paths, project, path)
        _segments(path)
        for candidate in ((row["metadata_json"] or {}).get("filename"), PurePosixPath(path).name):
            with suppress(DomainError):
                name = validate_filename(candidate)
                break
        else:
            raise invalid("The document has no file name that can be sent", "filename")
        scope = {"kind": "global"} if project_id is None else {"kind": "project", "project_id": project_id}
        binding = {"version": BINDING_VERSION, "type": "document", "principal_id": ctx.principal_id, "scope": scope,
                   "document_id": document_id, "document_kind": kind, "reader": reader}
        return AuthorizedSource("document", str(root), path, name, binding)
