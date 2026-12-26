"""The owner's viewer: metadata, preview, download, saved history and the one edit of a file or document.

Only the installation owner reaches this (the HTTP route checks); reading records nothing.
"""
from __future__ import annotations

from contextlib import closing, contextmanager
import hashlib
from pathlib import Path
import posixpath
import re
from urllib.parse import quote, urlsplit

from qorqut.atomic_write import atomic_write
from qorqut.composition.locations import document_location, document_path_at, document_path_at_global
from qorqut_operations.contracts import DomainError, plain
from qorqut_operations.document_history.text import BASELINE_AUTHOR, EXTERNAL_AUTHOR

from . import content_edit, files, previews, text_edits
from .inline_images import inline_images
from .paths import editable_place, normalize_path, parse_selector, viewer_url

API = "/api/root/files"
PAGE_EMBED_BYTES = 8 * 1024 * 1024
DIFF_CHARS = 1024 * 1024
EDIT_BYTES = min(1024 * 1024, previews.PREVIEW_BYTES)
SAVE_REQUEST_BYTES = 4 * 1024 * 1024
EDIT_MODES = {"text": ["text"], "markdown": ["text"], "html": ["page_text", "text"]}
SYSTEM_AUTHORS = {BASELINE_AUTHOR: "History baseline (earlier edits were not recorded)",
                  EXTERNAL_AUTHOR: "Edited outside Qorqut"}


def _refused(message):
    return DomainError("validation_error", message)


def positive(value, name, *, maximum=2**31 - 1):
    if not isinstance(value, str) or not value.isdecimal() or not 1 <= int(value) <= maximum:
        raise _refused(f"{name} must be a positive integer")
    return int(value)


def parse_history_query(items, roots):
    """(Selector, arguments of a history page or of a two-version diff)."""
    selected, arguments = [], {}
    for key, value in items:
        if key not in ("before_version", "limit", "from_version", "to_version"):
            selected.append((key, value))
        elif key in arguments:
            raise _refused(f"Duplicate field: {key}")
        else:
            arguments[key] = positive(value, key, maximum=200 if key == "limit" else 2**31 - 1)
    selector = parse_selector(selected, roots)
    if not selector.is_document or selector.version is not None:
        raise _refused("History is read for a document_id (with project_id unless Global)")
    diff = {"from_version", "to_version"} & arguments.keys()
    if diff and (len(diff) != 2 or {"before_version", "limit"} & arguments.keys()):
        raise _refused("A comparison needs from_version and to_version only")
    return selector, arguments


def _edited_bytes(text):
    try:
        data = text.encode("utf-8")
    except UnicodeEncodeError:
        raise _refused("The text is not valid UTF-8") from None
    if len(data) > EDIT_BYTES:
        raise _refused("The text is larger than 1 MiB")
    return data


def content_disposition(name):
    fallback = "".join(char if 32 < ord(char) < 127 and char not in '"\\;%/' else "_" for char in name) or "download"
    return f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{quote(name, safe='')}"


def version_name(name, version):
    stem, dot, ext = name.rpartition(".")
    return f"{stem}.v{version}.{ext}" if dot and stem else f"{name}.v{version}"


def _name(location):
    return location.rsplit("/", 1)[-1]


@contextmanager
def _closed_on_error(body):
    try:
        yield
    except BaseException:
        if not isinstance(body, bytes):
            body.close()
        raise


class FileViewer:
    """``scope`` maps a project ID (None for Global) to the owner's invocation context."""

    def __init__(self, runtime, scope):
        self.runtime, self.scope = runtime, scope
        self.root = Path(runtime.root).resolve(strict=True)
        self.roots = tuple(dict.fromkeys((str(self.root), str(runtime.root))))

    def selector(self, items):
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
        project = None
        if row["project_id"] is not None:
            project = uow.connection.execute("SELECT slug FROM projects WHERE id=?", (row["project_id"],)).fetchone()
            if project is None:
                raise DomainError("forbidden", "The registered document is outside the operations root")
        return normalize_path(document_location(self._paths(), project, row["path"]), ())

    def document(self, selector):
        """(row, scope context, location)."""
        ctx = self.scope(selector.project_id)
        with self.runtime.database.read() as uow:
            row = self._store().get(ctx, selector.document_id, uow)
            if row["project_id"] != selector.project_id:  # a link never re-scopes a document
                raise DomainError("not_found", "Document not found")
            return row, ctx, self.location(row, uow)

    def managed_for_path(self, relative):
        """The only registered document at this location, else None."""
        paths = self._paths()
        with self.runtime.database.read() as uow:
            connection = uow.connection
            candidates = [(None, document_path_at_global(paths, relative))]
            candidates += [(project["id"], document_path_at(paths, project, relative))
                           for project in connection.execute("SELECT * FROM projects")]
            found = [row for project_id, path in candidates if path is not None for row in connection.execute(
                "SELECT id, project_id, kind, revision FROM documents WHERE project_id IS ? AND path = ?",
                (project_id, path))]
        return dict(found[0]) if len(found) == 1 else None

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
        row, ctx, location = self.document(selector)
        data = self.read_history(ctx, row["id"], **arguments)
        result = {"document_id": row["id"], "project_id": row["project_id"],
                  "current_revision": data["current_revision"]}
        if "diff" in data:
            diff = data["diff"]
            return {**result, "from_version": data["from_version"], "to_version": data["to_version"],
                    "diff": diff[:DIFF_CHARS], "diff_truncated": len(diff) > DIFF_CHARS}
        names = self._author_names({item["author_id"] for item in data["versions"]})
        versions = [self._version(item, names) for item in data["versions"]]
        current = None if "before_version" in arguments else self._current_hash(location)
        return {**result, "versions": versions, "next_before_version": data["next_before_version"],
                "current_content_sha256": current,
                "current_matches_latest": (None if current is None or not versions
                                           else current == versions[0]["content_sha256"])}

    def _current_hash(self, location):
        try:
            with closing(files.open_regular(self.root, location)) as opened:
                return opened.sha256(previews.PREVIEW_BYTES)
        except DomainError:
            return None

    def _saved_version(self, ctx, document_id, number):
        versions = self.read_history(ctx, document_id, before_version=number + 1, limit=1)["versions"]
        if not versions or versions[0]["history_version"] != number:
            raise DomainError("not_found", "No saved version with this number")
        return self._version(versions[0], self._author_names({versions[0]["author_id"]}))

    def metadata(self, selector):
        if selector.is_document:
            row, ctx, location = self.document(selector)
            managed = self._managed(row, ctx, selector.project_id)
        else:
            row, ctx, location, managed = None, None, selector.path, None
            if found := self.managed_for_path(location):
                try:
                    managed = self._managed(found, self.scope(found["project_id"]), found["project_id"])
                except DomainError:
                    pass  # e.g. an archived project: show the plain file
        name = _name(location)
        base = {"name": name, "path": location, "managed": managed}
        if selector.version is not None:
            saved = self._saved_version(ctx, row["id"], selector.version)
            return {**base, "current": False, "version": saved, "size": None, "modified_at": saved["created_at"],
                    "preview_kind": previews.kind_for(name), "binary": False,
                    "urls": self._urls(selector, managed), "editable": False, "sha256": None, "edit_modes": []}
        with closing(files.open_regular(self.root, location)) as opened:
            head, _ = opened.read_preview(previews.SNIFF_BYTES)
            kind = previews.sniff(name, head)
            return {**base, "current": True, "version": None, "size": opened.size, "modified_at": opened.modified_at,
                    "preview_kind": kind, "binary": kind in {"binary", "pdf", "video"},
                    "preview_limit": previews.PREVIEW_BYTES,
                    "urls": self._urls(selector, managed), **self._edit_fields(location, opened)}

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

    def _urls(self, selector, managed):
        view = selector.url()
        query = urlsplit(view).query
        result = {"view": view, "content": f"{API}/content?{query}", "download": f"{API}/download?{query}",
                  "copy": view, **{kind: f"{API}/{kind}?{query}" for kind in ("image", "pdf", "video", "page")}}
        if managed and managed["history_available"] and not selector.is_document:
            result["copy"] = managed["stable_url"]
        if selector.version is not None:
            result["current"] = viewer_url(document_id=selector.document_id, project_id=selector.project_id)
        return result

    def _saved_bytes(self, selector):
        row, ctx, location = self.document(selector)
        saved = self.read_history(ctx, row["id"], version=selector.version)["version"]
        return location, saved["content"].encode("utf-8")

    def _location_of(self, selector):
        return self.document(selector)[2] if selector.is_document else selector.path

    def content(self, selector):
        if selector.version is not None:
            location, data = self._saved_bytes(selector)
            # A saved version never picks up today's sibling images.
            return {**previews.build_preview(
                _name(location), data[:previews.PREVIEW_BYTES], truncated=len(data) > previews.PREVIEW_BYTES,
                size=len(data), base_dir=posixpath.dirname(location),
                embed_images=lambda text: self._embed_images(text, location, historical=True)),
                "editable": False, "sha256": None, "edit_modes": []}
        with closing(files.open_regular(self.root, self._location_of(selector))) as opened:
            location = opened.relative
            data, truncated = opened.read_preview(previews.PREVIEW_BYTES)
            return {**previews.build_preview(
                opened.name, data, truncated=truncated, size=opened.size, base_dir=posixpath.dirname(location),
                embed_images=lambda text: self._embed_images(text, location)),
                **self._edit_fields(location, opened)}

    def _editable(self, location, opened):
        """(piece folder, file in it, sha256, kind) when the owner may edit this current file, else None."""
        place = editable_place(location)
        if place is None or opened.size > EDIT_BYTES:
            return None
        data, truncated = opened.read_preview(EDIT_BYTES)
        if truncated or previews.decode(data, truncated=False) is None:
            return None
        kind = previews.sniff(opened.name, data[:previews.SNIFF_BYTES])
        if kind not in EDIT_MODES:
            return None
        digest = opened.sha256(EDIT_BYTES)
        if digest is None or self.managed_for_path(location) is not None:
            return None
        return (*place, digest, kind)

    def _edit_fields(self, location, opened):
        place = self._editable(location, opened)
        modes = list(EDIT_MODES[place[3]]) if place else []
        return {"editable": bool(modes), "sha256": place[2] if place else None, "edit_modes": modes}

    def save(self, selector, text=None, expected_sha256=None, *, edits=None):
        """Replaces an editable file with ``text``, or applies ``edits`` to an HTML page, then commits it.

        ``expected_sha256`` must match the current file; unchanged bytes write nothing.
        """
        location = selector.path
        if location is None:
            raise _refused("A save names a file path")
        if (text is None) == (edits is None):
            raise _refused("A save names exactly one of text or edits")
        if edits is None:
            if not isinstance(text, str):
                raise _refused("text must be a string")
            data = _edited_bytes(text)
        if not isinstance(expected_sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", expected_sha256):
            raise _refused("expected_sha256 must be the file's sha256 as the page read it")
        with closing(files.open_regular(self.root, location, redirect=False)) as opened:
            place = self._editable(location, opened)
            if place is None:
                raise DomainError("forbidden", "This file is not an editable file in a project's content folder")
            current, _ = opened.read_preview(EDIT_BYTES)
            mode = opened.mode
            if edits is not None:
                if place[3] != "html":
                    raise _refused("edits apply only to an HTML page")
                data = _edited_bytes(text_edits.apply_text_edits(current.decode("utf-8"), edits))
            if opened.sha256(EDIT_BYTES) != expected_sha256:
                raise DomainError("conflict", "This file changed since it was opened")
        answer = {"path": location, "size": len(data), "sha256": hashlib.sha256(data).hexdigest(),
                  "committed": False, "version": None, "unchanged": data == current}
        if answer["unchanged"]:
            return answer
        atomic_write(self.root / location, data, mode=mode)
        committed, version = content_edit.record(self.root / place[0], place[1])
        return {**answer, "committed": committed, "version": version}

    def _embed_images(self, text, location, *, historical=False):
        opener = None if historical else lambda path: files.open_regular(self.root, path)
        rendered, counts = inline_images(text, posixpath.dirname(location), opener)
        return rendered, {**counts, "historical": historical}

    def download(self, selector):
        """(filename, size, opened file, or bytes of a saved version)."""
        if selector.version is not None:
            location, data = self._saved_bytes(selector)
            return version_name(_name(location), selector.version), len(data), data
        opened = files.open_regular(self.root, self._location_of(selector))
        return opened.name, opened.size, opened

    def _recognized(self, selector, recognize, kind):
        name, size, body = self.download(selector)
        with _closed_on_error(body):
            head = body[:previews.SNIFF_BYTES] if isinstance(body, bytes) else body.read_preview(previews.SNIFF_BYTES)[0]
            if not (found := recognize(head)):
                raise _refused(f"This file is not a {kind}")
            return name, found, size, body

    def image(self, selector):
        return self._recognized(selector, previews.image_mime, "supported image")[1:]

    def page(self, selector):
        name, size, body = self.download(selector)
        with _closed_on_error(body):
            if name.rsplit(".", 1)[-1].lower() not in previews.HTML_EXTENSIONS:
                raise _refused("This file is not an HTML page")
            if selector.version is None and size <= PAGE_EMBED_BYTES:
                source = body.read_preview(PAGE_EMBED_BYTES)[0].decode("utf-8", "replace")
                out = self._embed_images(source, body.relative)[0].encode("utf-8")
                body.close()
                return name, len(out), out
            return name, size, body

    def video(self, selector):
        return self._recognized(selector, previews.video_mime, "supported video")[1:]

    def pdf(self, selector):
        name, _, size, body = self._recognized(selector, previews.is_pdf, "PDF")
        return name, size, body
