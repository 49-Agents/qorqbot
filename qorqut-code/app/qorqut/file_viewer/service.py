"""The owner's file viewer: one resolver for metadata, preview, download, saved history and one edit.

A file is named by an operations-root-relative ``path`` (always its current
contents) or by a registered ``document_id`` (current contents at its present
location, or one saved version). Only the installation owner reaches this (the
HTTP route checks that first); agents never do. Reading records no history and
creates no document ID; the one write, ``save``, replaces the text of a file in
a project's own ``content`` folder (or only the text runs of an HTML page there)
and is checked against the hash the page opened.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
import posixpath
import re
from urllib.parse import quote, urlsplit

from qorqut_operations.contracts import DomainError, InvocationContext, plain
from qorqut.atomic_write import atomic_write
from qorqut.composition.locations import document_location, document_path_at, document_path_at_global
from qorqut_operations.document_history.text import BASELINE_AUTHOR, EXTERNAL_AUTHOR

from . import content_edit, files, previews, text_edits
from .inline_images import inline_images
from .paths import Selector, editable_place, normalize_path, viewer_url

API = "/api/root/files"
PAGE_EMBED_BYTES = 8 * 1024 * 1024  # A current HTML page up to this size has its local images embedded before it is served.
DIFF_CHARS = 1024 * 1024
EDIT_BYTES = min(1024 * 1024, previews.PREVIEW_BYTES)  # The largest file the owner may edit: 1 MiB, and never more than one whole preview.
SAVE_REQUEST_BYTES = 4 * 1024 * 1024  # The JSON body of a save: 1 MiB of text, escaped, and its other fields.
EDITABLE_KINDS = {"text", "markdown", "html"}
# How the owner edits a file of each kind: a plain textarea of the whole source, and for an HTML page also its own text
# on the rendered page (``page_text``). ``editable`` is true exactly when the list is not empty.
EDIT_MODES = {"text": ["text"], "markdown": ["text"], "html": ["page_text", "text"]}
HISTORY_LIMITS = {"before_version", "limit", "from_version", "to_version"}
SYSTEM_AUTHORS = {BASELINE_AUTHOR: "History baseline (earlier edits were not recorded)",
                  EXTERNAL_AUTHOR: "Edited outside Qorqut"}
SHA256 = re.compile(r"[0-9a-f]{64}")


def positive(value, name, *, maximum=2**31 - 1):
    if not isinstance(value, str) or not value.isdecimal() or not 1 <= int(value) <= maximum:
        raise DomainError("validation_error", f"{name} must be a positive integer")
    return int(value)


def parse_history_query(items, roots):
    """``(Selector, history arguments)`` from a history query: a document plus a page or a two-version diff."""
    from .paths import parse_selector
    selected, arguments = [], {}
    for key, value in items:
        if key in HISTORY_LIMITS:
            if key in arguments:
                raise DomainError("validation_error", f"Duplicate field: {key}")
            arguments[key] = positive(value, key, maximum=200 if key == "limit" else 2**31 - 1)
        else:
            selected.append((key, value))
    selector = parse_selector(selected, roots)
    if not selector.is_document or selector.version is not None:
        raise DomainError("validation_error", "History is read for a document_id (with project_id unless Global)")
    diff = {"from_version", "to_version"} & arguments.keys()
    if diff and (len(diff) != 2 or {"before_version", "limit"} & arguments.keys()):
        raise DomainError("validation_error", "A comparison needs from_version and to_version only")
    return selector, arguments


def content_disposition(name):
    """An attachment header whose names cannot carry a quote, separator or line break."""
    fallback = "".join(char if 32 < ord(char) < 127 and char not in '"\\;%/' else "_" for char in name) or "download"
    return f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{quote(name, safe='')}"


def version_name(name, version):
    stem, dot, ext = name.rpartition(".")
    return f"{stem}.v{version}.{ext}" if dot and stem else f"{name}.v{version}"


class FileViewer:
    """Bound to one ``runtime``; ``scope`` maps a project ID (or None for Global) to the owner's invocation context."""

    def __init__(self, runtime, scope):
        self.runtime, self.scope = runtime, scope
        self.root = Path(runtime.root).resolve(strict=True)
        self.roots = tuple(dict.fromkeys((str(self.root), str(runtime.root))))

    # Selection

    def selector(self, items):
        from .paths import parse_selector
        return parse_selector(items, self.roots)

    def _store(self):
        domains = getattr(self.runtime, "domains", None)
        if domains is None:
            raise DomainError("operation_unavailable", "Registered documents are not available in this configuration")
        return domains.documents.store

    def _paths(self):
        paths = getattr(self.runtime, "paths", None)
        if paths is None:
            raise DomainError("invalid_configuration", "The file viewer requires the explicit instance paths")
        return paths

    def location(self, row, uow):
        """The registered document's present root-relative location."""
        if row["project_id"] is None:
            return normalize_path(document_location(self._paths(), None, row["path"]), ())
        project = uow.connection.execute("SELECT slug FROM projects WHERE id=?", (row["project_id"],)).fetchone()
        if project is None:
            raise DomainError("forbidden", "The registered document is outside the operations root")
        return normalize_path(document_location(self._paths(), project, row["path"]), ())

    def document(self, selector):
        """``(row, scope context, location)`` for a document selector, through the existing document rules."""
        ctx = self.scope(selector.project_id)
        with self.runtime.database.read() as uow:
            row = self._store().get(ctx, selector.document_id, uow)
            if row["project_id"] != selector.project_id:
                # A link never re-scopes a document: a project ID must be the owner's, and Global means Global.
                raise DomainError("not_found", "Document not found")
            return row, ctx, self.location(row, uow)

    def managed_for_path(self, relative):
        """The one registered document at this location, or None (none, or more than one)."""
        paths = self._paths()
        with self.runtime.database.read() as uow:
            connection = uow.connection
            candidates = [(None, document_path_at_global(paths, relative))]
            for project in connection.execute("SELECT * FROM projects"):
                candidates.append((project["id"], document_path_at(paths, project, relative)))
            found = [row for project_id, path in candidates if path is not None for row in connection.execute(
                "SELECT id, project_id, kind, revision FROM documents WHERE project_id IS ? AND path = ?",
                (project_id, path))]
        return dict(found[0]) if len(found) == 1 else None

    # History through the existing owner-only operation

    def read_history(self, ctx, document_id, **arguments):
        result = self.runtime.application.invoke(
            ctx, "document_history_get", {"source_kind": "document", "source_id": document_id, **arguments})
        if result.status != "ok":
            error = result.error or {}
            raise DomainError(error.get("code", "operation_failed"), error.get("message", "History is unavailable"))
        return plain(result.data)

    def _history_available(self, ctx, document_id):
        try:
            return bool(self.read_history(ctx, document_id, limit=1)["versions"])
        except DomainError:
            return False

    def _author_names(self, identities):
        names = {identity: SYSTEM_AUTHORS.get(identity, identity) for identity in identities}
        people = [identity for identity in identities if not identity.startswith("system:")]
        if people:
            with self.runtime.database.read() as uow:
                marks = ",".join("?" for _ in people)
                names.update({row["id"]: row["display_name"] for row in uow.connection.execute(
                    f"SELECT id, display_name FROM principals WHERE id IN ({marks})", people)})
        return names

    def _version(self, item, names):
        return {**item, "author_name": names.get(item["author_id"], item["author_id"])}

    def history(self, selector, arguments):
        """Saved versions (a page of metadata) or a unified diff of two, for one registered document."""
        row, ctx, location = self.document(selector)
        data = self.read_history(ctx, row["id"], **arguments)
        result = {"document_id": row["id"], "project_id": row["project_id"], "current_revision": data["current_revision"]}
        if "diff" in data:
            diff = data["diff"]
            return {**result, "from_version": data["from_version"], "to_version": data["to_version"],
                    "diff": diff[:DIFF_CHARS], "diff_truncated": len(diff) > DIFF_CHARS}
        names = self._author_names({item["author_id"] for item in data["versions"]})
        versions = [self._version(item, names) for item in data["versions"]]
        current = None
        if "before_version" not in arguments:
            current = self._current_hash(location)
        return {**result, "versions": versions, "next_before_version": data["next_before_version"],
                "current_content_sha256": current,
                "current_matches_latest": (None if current is None or not versions
                                           else current == versions[0]["content_sha256"])}

    def _current_hash(self, location):
        try:
            opened = files.open_regular(self.root, location)
        except DomainError:
            return None
        try:
            return opened.sha256(previews.PREVIEW_BYTES)
        finally:
            opened.close()

    def _saved_version(self, ctx, document_id, number):
        """The one saved version's metadata (no content)."""
        data = self.read_history(ctx, document_id, before_version=number + 1, limit=1)
        if not data["versions"] or data["versions"][0]["history_version"] != number:
            raise DomainError("not_found", "No saved version with this number")
        item = data["versions"][0]
        return self._version(item, self._author_names({item["author_id"]}))

    # Metadata, content, download

    def metadata(self, selector):
        if selector.is_document:
            row, ctx, location = self.document(selector)
            managed = self._managed(row, ctx, selector.project_id)
        else:
            row, ctx, location = None, None, selector.path
            found = self.managed_for_path(location)
            managed = None
            if found:
                try:
                    managed = self._managed(found, self.scope(found["project_id"]), found["project_id"])
                except DomainError:
                    managed = None  # An archived or unavailable project: show the plain current file.
        name = location.rsplit("/", 1)[-1]
        base = {"name": name, "path": location, "managed": managed}
        if selector.version is not None:
            saved = self._saved_version(ctx, row["id"], selector.version)
            return {**base, "current": False, "version": saved, "size": None, "modified_at": saved["created_at"],
                    "preview_kind": previews.kind_for(name), "binary": False,
                    "urls": self._urls(selector, managed, name), "editable": False, "sha256": None, "edit_modes": []}
        opened = files.open_regular(self.root, location)
        try:
            head, _ = opened.read_preview(previews.SNIFF_BYTES)
            kind = previews.sniff(name, head)
            return {**base, "current": True, "version": None, "size": opened.size, "modified_at": opened.modified_at,
                    # A PDF has no text preview: it stays ``binary`` for readers of `content` and is shown from `pdf`.
                    "preview_kind": kind, "binary": kind in {"binary", "pdf", "video"}, "preview_limit": previews.PREVIEW_BYTES,
                    "urls": self._urls(selector, managed, name), **self._edit_fields(location, opened)}
        finally:
            opened.close()

    def _managed(self, row, ctx, project_id):
        available = self._history_available(ctx, row["id"])
        project = None
        if project_id:
            with self.runtime.database.read() as uow:
                project = uow.connection.execute("SELECT slug, name FROM projects WHERE id=?", (project_id,)).fetchone()
        return {"document_id": row["id"], "project_id": project_id, "scope": "project" if project_id else "global",
                "project_name": project["name"] if project else None, "kind": row["kind"],
                "revision": row["revision"], "history_available": available,
                "stable_url": viewer_url(document_id=row["id"], project_id=project_id) if available else None}

    def _urls(self, selector, managed, name):
        query = urlsplit(selector.url()).query
        result = {"view": selector.url(), "content": f"{API}/content?{query}", "download": f"{API}/download?{query}",
                  "copy": selector.url(), "image": f"{API}/image?{query}", "pdf": f"{API}/pdf?{query}",
                  "video": f"{API}/video?{query}", "page": f"{API}/page?{query}"}
        if managed and managed["history_available"] and not selector.is_document:
            result["copy"] = managed["stable_url"]
        if selector.version is not None:
            result["current"] = viewer_url(document_id=selector.document_id, project_id=selector.project_id)
        return result

    def base_dir(self, location):
        return posixpath.dirname(location)

    def content(self, selector):
        if selector.version is not None:
            row, ctx, location = self.document(selector)
            saved = self.read_history(ctx, row["id"], version=selector.version)["version"]
            data = saved["content"].encode("utf-8")
            # A saved version never picks up the sibling images of today's file; their references are only counted.
            return {**previews.build_preview(location.rsplit("/", 1)[-1], data[:previews.PREVIEW_BYTES],
                                             truncated=len(data) > previews.PREVIEW_BYTES, size=len(data),
                                             base_dir=self.base_dir(location),
                                             embed_images=lambda text: self._embed_images(text, location, historical=True)),
                    "editable": False, "sha256": None, "edit_modes": []}
        location = self.document(selector)[2] if selector.is_document else selector.path
        opened = files.open_regular(self.root, location)
        try:
            location = opened.relative
            data, truncated = opened.read_preview(previews.PREVIEW_BYTES)
            return {**previews.build_preview(opened.name, data, truncated=truncated, size=opened.size,
                                             base_dir=self.base_dir(location),
                                             embed_images=lambda text: self._embed_images(text, location)),
                    **self._edit_fields(location, opened)}
        finally:
            opened.close()

    # Editing one file in a project's own content folder

    def _editable(self, location, opened):
        """``(piece folder, file within it, sha256, preview kind)`` for the current file the owner may edit, else None.

        A file is editable when it is a regular file of a project's ``content`` folder with no symlink anywhere on its
        path (``open_regular`` has already refused those), with no hidden part below ``content``, its preview kind is
        text, Markdown or HTML, it fits one whole preview (``EDIT_BYTES``) as valid UTF-8, it is not a registered
        document and it is the current file. The hash is the one a save is checked against."""
        place = editable_place(location)
        if place is None or opened.size > EDIT_BYTES:
            return None
        data, truncated = opened.read_preview(EDIT_BYTES)
        if truncated or previews.decode(data, truncated=False) is None:
            return None
        kind = previews.sniff(opened.name, data[:previews.SNIFF_BYTES])
        if kind not in EDITABLE_KINDS:
            return None
        digest = opened.sha256(EDIT_BYTES)
        if digest is None or self.managed_for_path(location) is not None:
            return None
        return (*place, digest, kind)

    def _edit_fields(self, location, opened):
        """The ``editable``/``sha256``/``edit_modes`` fields of a metadata or content answer for this current file."""
        place = self._editable(location, opened)
        modes = list(EDIT_MODES.get(place[3], ())) if place else []
        return {"editable": bool(modes), "sha256": place[2] if place else None, "edit_modes": modes}

    def save(self, selector, text=None, expected_sha256=None, *, edits=None):
        """Replace one editable file's text atomically, then commit it in its piece folder's own repository.

        Exactly one of ``text`` (the whole source, as the textarea holds it) and ``edits`` (``text_edits``'s list of
        text-run changes, allowed only for an HTML page) is given. Never creates a file and never writes outside the
        area ``_editable`` allows. After a successful apply the save continues exactly as a text save: a file whose
        current hash is not ``expected_sha256`` is refused before anything is written, so a concurrent edit is never
        overwritten; an edit set that names no run is refused the same way, and a text that is byte-identical to the
        file as it is now writes nothing and touches no repository."""
        location = selector.path
        if location is None:
            raise DomainError("validation_error", "A save names a file path")
        if (text is None) == (edits is None):
            raise DomainError("validation_error", "A save names exactly one of text or edits")
        data = None
        if edits is None:
            if not isinstance(text, str):
                raise DomainError("validation_error", "text must be a string")
            try:
                data = text.encode("utf-8")
            except UnicodeEncodeError:
                raise DomainError("validation_error", "The text is not valid UTF-8") from None
            if len(data) > EDIT_BYTES:
                raise DomainError("validation_error", "The text is larger than 1 MiB")
        if not isinstance(expected_sha256, str) or not SHA256.fullmatch(expected_sha256):
            raise DomainError("validation_error", "expected_sha256 must be the file's sha256 as the page read it")
        opened = files.open_regular(self.root, location, redirect=False)
        try:
            place = self._editable(location, opened)
            if place is None:
                raise DomainError("forbidden", "This file is not an editable file in a project's content folder")
            current, _ = opened.read_preview(EDIT_BYTES)
            mode = opened.mode
            if edits is not None:
                if place[3] != "html":
                    raise DomainError("validation_error", "edits apply only to an HTML page")
                # The file was read as whole valid UTF-8 (``_editable`` checked it), so decoding keeps every byte.
                edited = text_edits.apply_text_edits(current.decode("utf-8"), edits)
                try:
                    data = edited.encode("utf-8")
                except UnicodeEncodeError:
                    raise DomainError("validation_error", "The text is not valid UTF-8") from None
                if len(data) > EDIT_BYTES:
                    raise DomainError("validation_error", "The text is larger than 1 MiB")
            if opened.sha256(EDIT_BYTES) != expected_sha256:
                raise DomainError("conflict", "This file changed since it was opened")
        finally:
            opened.close()
        answer = {"path": location, "size": len(data), "sha256": hashlib.sha256(data).hexdigest(),
                  "committed": False, "version": None, "unchanged": data == current}
        if answer["unchanged"]:
            return answer     # Nothing changed: the file keeps its bytes, its time and its repository.
        atomic_write(self.root / location, data, mode=mode)
        committed, version = content_edit.record(self.root / place[0], place[1])
        return {**answer, "committed": committed, "version": version}

    def _embed_images(self, text, location, *, historical=False):
        rendered, counts = inline_images(text, self.base_dir(location), None if historical else lambda path: files.open_regular(self.root, path))
        return rendered, {**counts, "historical": historical}

    def download(self, selector):
        """``(filename, size, opened file or bytes)``: the open file to stream, or a saved version's exact text."""
        if selector.version is not None:
            row, ctx, location = self.document(selector)
            saved = self.read_history(ctx, row["id"], version=selector.version)["version"]
            data = saved["content"].encode("utf-8")
            return version_name(location.rsplit("/", 1)[-1], selector.version), len(data), data
        location = self.document(selector)[2] if selector.is_document else selector.path
        opened = files.open_regular(self.root, location)
        return opened.name, opened.size, opened

    def image(self, selector):
        """Stream recognized raster bytes through the same owner-only safe resolver."""
        name, size, body = self.download(selector)
        try:
            head = body[:previews.SNIFF_BYTES] if isinstance(body, bytes) else body.read_preview(previews.SNIFF_BYTES)[0]
            mime = previews.image_mime(head)
            if mime is None:
                raise DomainError("validation_error", "This file is not a supported image")
            return mime, size, body
        except BaseException:
            if not isinstance(body, bytes):
                body.close()
            raise

    def page(self, selector):
        """``(filename, size, body)`` of an HTML file to run as a page in the viewer's sandboxed frame.

        Decided by the name (HTML has no signature). A current file up to ``PAGE_EMBED_BYTES`` has its local images embedded
        first, as the static preview does; anything larger is served as it is."""
        name, size, body = self.download(selector)
        try:
            if name.rsplit(".", 1)[-1].lower() not in previews.HTML_EXTENSIONS:
                raise DomainError("validation_error", "This file is not an HTML page")
            if selector.version is None and size <= PAGE_EMBED_BYTES:
                data = body if isinstance(body, bytes) else body.read_preview(PAGE_EMBED_BYTES)[0]
                location = (self.document(selector)[2] if selector.is_document else selector.path) if isinstance(body, bytes) else body.relative
                text, _ = self._embed_images(data.decode("utf-8", "replace"), location)
                if not isinstance(body, bytes):
                    body.close()
                out = text.encode("utf-8")
                return name, len(out), out
            return name, size, body
        except BaseException:
            if not isinstance(body, bytes):
                body.close()
            raise

    def video(self, selector):
        """``(mime, size, body)`` for a file whose own signature says video; never decided by its name."""
        name, size, body = self.download(selector)
        try:
            head = body[:previews.SNIFF_BYTES] if isinstance(body, bytes) else body.read_preview(previews.SNIFF_BYTES)[0]
            mime = previews.video_mime(head)
            if mime is None:
                raise DomainError("validation_error", "This file is not a supported video")
            return mime, size, body
        except BaseException:
            if not isinstance(body, bytes):
                body.close()
            raise

    def pdf(self, selector):
        """``(filename, size, body)`` for a file whose own header says PDF, for the browser's PDF viewer."""
        name, size, body = self.download(selector)
        try:
            head = body[:previews.SNIFF_BYTES] if isinstance(body, bytes) else body.read_preview(previews.SNIFF_BYTES)[0]
            if not previews.is_pdf(head):
                raise DomainError("validation_error", "This file is not a PDF")
            return name, size, body
        except BaseException:
            if not isinstance(body, bytes):
                body.close()
            raise
