from __future__ import annotations

import base64
from concurrent.futures import ThreadPoolExecutor
import contextlib
import hashlib
import mimetypes
import os
import tempfile
import time
from types import SimpleNamespace

from qorqut_operations.application.plans import schema
from qorqut_operations.contracts import DomainError, plain

from .sources import FileSources, complete_document_source
from .validation import validate_filename, validate_sha256

MAX_FILES = 10
MAX_BYTES = 20 * 1024 * 1024  # the email engine's limit on all files of one mail, forwarded ones included
MAX_GMAIL_BYTES = 25 * 1024 * 1024  # and on an assembled Gmail message
KEEP_DAYS = 14
NO_FILE = "The fixed copy of an attached file is no longer available; propose the mail again"
INLINE_GONE = "This card's file was typed into the call by an earlier version and cannot be sent; propose the mail again"
_TYPES = mimetypes.MimeTypes()
# Shown in the owner's browser, decided by the leading bytes and never by the name; all else is downloaded.
_SHOWN = {b"%PDF-": "application/pdf", b"\x89PNG\r\n\x1a\n": "image/png", b"\xff\xd8\xff": "image/jpeg",
          b"GIF87a": "image/gif", b"GIF89a": "image/gif"}
_NAMED = ("SELECT 1 FROM signoffs WHERE state IN ('pending','approved','failed') AND instr(preview_json,?) "
          "UNION ALL SELECT 1 FROM jobs WHERE kind=? AND state NOT IN ('succeeded','failed','cancelled') "
          "AND instr(definition_ref_json,?) LIMIT 1")


def attachments_schema(limit):
    item = schema({"source": {"type": "object"}, "expected_sha256": {"type": "string"}}, ("source", "expected_sha256"))
    return {"type": "array", "maxItems": MAX_FILES, "items": item, "description":
            'Files, each with its SHA-256 as whatsapp_send_file takes one. source: {"type": "workspace", "path": '
            '"exports/… or downloads/…"} or {"type": "document", "document_id"}. ' + limit
            + " A copy made now is what is sent."}


def complete_attachment_sources(application, ctx, arguments, uow):
    items = arguments.get("attachments") or []
    done = [complete_document_source(application, ctx, item, uow) for item in items]
    if all(new is old for new, old in zip(done, items)):
        return arguments
    return {**plain(arguments), "attachments": [plain(item) for item in done]}


def _mib(value):
    return f"{value / 1048576:.1f} MiB"


def _too_large(problem):
    return DomainError("validation_error", f"{problem} Send fewer or smaller files, or a link.")


def _gone():
    return DomainError("file_unavailable", NO_FILE)


def _publish(temporary, target):
    try:
        with open(temporary, "rb") as written:
            os.fsync(written.fileno())
        os.replace(temporary, target)
    except BaseException:
        os.unlink(temporary)
        raise


def assembled_bytes(sizes, body):
    def encoded(size):
        characters = 4 * ((size + 2) // 3)
        return characters + 2 * ((characters + 75) // 76)

    return sum(encoded(size) + 1024 for size in sizes) + encoded(len(body.encode("utf-8", "replace"))) + 8192


def check_size(files, forwarded, body, *, assembled_limit=None):
    """``forwarded``: byte sizes of a forwarded message's own files."""
    sizes = [item["size"] for item in files] + [int(size or 0) for size in forwarded]
    note = " (the forwarded message's own files count)" if forwarded else ""
    if (total := sum(sizes)) > MAX_BYTES:
        raise _too_large(f"The files of this mail are {_mib(total)} together{note}; the limit is {_mib(MAX_BYTES)}.")
    if assembled_limit is not None and (weight := assembled_bytes(sizes, body)) > assembled_limit:
        raise _too_large(f"Assembled, this mail would be {_mib(weight)}{note}; Gmail takes {_mib(assembled_limit)}, "
                         f"about {_mib(assembled_limit * 0.72)} of files.")


class Outbox:
    def __init__(self, application, private, *, paths=None, domains=None):
        self.private = private
        self.sources = FileSources(SimpleNamespace(application=application, paths=paths, domains=domains))

    @classmethod
    def of(cls, runtime, extension_id):
        return cls(runtime.application, runtime.extension_private(extension_id), paths=runtime.paths,
                   domains=getattr(runtime, "domains", None))

    def _folder(self, *, create=False):
        try:
            return self.private.folder("outbox", create=create)
        except (DomainError, OSError):
            raise _gone() from None

    def freeze(self, ctx, items, uow):
        if not items:
            return []
        folder, frozen, total, published = self._folder(create=True), [], 0, []
        # Concurrent fsyncs share journal commits: one after another, a few dozen files make the caller's unit of
        # work slow enough for storage to warn. Leaving the pool waits for every copy, also after a refusal.
        with ThreadPoolExecutor() as pool:
            for item in items:
                source = self.sources.authorize(ctx, item["source"], uow)
                name = validate_filename(source.filename)
                descriptor, temporary = tempfile.mkstemp(dir=folder, prefix=".proposed-")
                try:
                    with os.fdopen(descriptor, "wb") as sink, self.sources.open_source(source) as opened:
                        total += opened.size
                        if total > MAX_BYTES:
                            raise _too_large(f"The files of this mail are over the limit: {_mib(total)} with {name}; "
                                             f"the limit is {_mib(MAX_BYTES)}.")
                        copy = opened.copy_to(sink, limit=MAX_BYTES, expected_sha256=item["expected_sha256"])
                except BaseException:
                    os.unlink(temporary)
                    raise
                published.append(pool.submit(_publish, temporary, folder / copy.sha256))
                kind = _TYPES.guess_type(name)[0] or "application/octet-stream"
                frozen.append({"filename": name, "content_type": kind, "size": copy.size, "sha256": copy.sha256})
        for result in published:
            result.result()
        return frozen

    def read(self, sha256):
        validate_sha256(sha256, "sha256")
        try:
            data = (self._folder() / sha256).read_bytes()
        except OSError:
            raise _gone() from None
        if hashlib.sha256(data).hexdigest() != sha256:
            raise _gone()
        return data

    def verify(self, files):
        """Also touches each copy, which restarts its ``KEEP_DAYS``; ``read`` proves the digest at the send."""
        for item in files:
            path = self._folder() / item["sha256"]
            try:
                size = os.lstat(path).st_size
            except OSError:
                size = None
            if size != item["size"]:
                raise _gone()
            os.utime(path)

    def engine_attachments(self, files):
        return [{"filename": item["filename"], "content_type": item["content_type"], "sha256": item["sha256"],
                 "data_base64": base64.b64encode(self.read(item["sha256"])).decode()} for item in files]

    def prune(self, uow, program):
        try:
            folder = self._folder()
        except DomainError:
            return
        cutoff = time.time() - KEEP_DAYS * 86400
        for path in list(folder.iterdir()):
            with contextlib.suppress(OSError):
                if path.lstat().st_mtime < cutoff and uow.connection.execute(
                        _NAMED, (path.name, program, path.name)).fetchone() is None:
                    path.unlink()


def refuse_inline(arguments):
    if any("source" not in item for item in arguments.get("attachments") or ()):
        raise DomainError("revision_conflict", INLINE_GONE)


def job_files(job_values, arguments):
    asked = [item.get("expected_sha256") for item in arguments.get("attachments") or ()]
    files = plain((job_values.get("definition_ref_json") or {}).get("mail_files") or [])
    if [item.get("sha256") for item in files] != asked:
        raise DomainError("invalid_plan", "The mail job's files differ from the reviewed ones")
    return files


def owner_route(outbox):
    """Handler of ``GET …/file?sha256=&name=``, for the owner's dashboard only; ``outbox()`` gives the ``Outbox``."""
    async def handle(api, request, actor, request_id):
        import anyio
        from starlette.responses import Response
        from qorqut.file_viewer.service import content_disposition

        if request.headers.get("authorization") is not None:
            raise DomainError("forbidden", "Attached files are opened from the owner's dashboard")
        name = validate_filename(request.query_params.get("name") or "attachment")
        data = await anyio.to_thread.run_sync(outbox().read, request.query_params.get("sha256") or "")
        kind = next((kind for start, kind in _SHOWN.items() if data.startswith(start)), None)
        disposition = content_disposition(name)
        headers = {"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff",
                   "Content-Disposition": disposition.replace("attachment", "inline", 1) if kind else disposition}
        if kind:
            headers["Content-Security-Policy"] = "default-src 'none'" + ("" if kind == "application/pdf" else "; sandbox")
        return Response(data, media_type=kind or "application/octet-stream", headers=headers)

    return handle
