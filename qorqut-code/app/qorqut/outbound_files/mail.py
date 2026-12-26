"""The files of a mail, for both mail extensions: named and authorized like every outbound file, copied once when the mail
is proposed, and sent from that copy.

The agent names each file by its source and the SHA-256 it expects, as ``whatsapp_send_file`` does. The proposal copies the
file into the extension's private ``outbox`` folder under its digest and freezes its name, type, size and digest. The card
shows them, the owner opens that copy, and the send reads that copy and no other: a file changed later never replaces it.
A copy stays while a card waits or a job is unfinished; after that it is removed once it is ``KEEP_DAYS`` old."""

from __future__ import annotations

import base64
import hashlib
import mimetypes
import os
import tempfile
import time

from qorqut_operations.application.plans import schema
from qorqut_operations.contracts import DomainError, plain

from .sources import FileSources, complete_document_source
from .validation import validate_filename, validate_sha256

MAX_FILES = 10
MAX_BYTES = 20 * 1024 * 1024                  # the email engine's limit on the files of one mail, forwarded ones included
MAX_GMAIL_BYTES = 25 * 1024 * 1024            # the email engine's limit on an assembled Gmail message
KEEP_DAYS = 14
NO_FILE = "The fixed copy of an attached file is no longer available; propose the mail again"
INLINE_GONE = "This card's file was typed into the call by an earlier version and cannot be sent; propose the mail again"
_TYPES = mimetypes.MimeTypes()
# What the owner's browser may show by itself; every other file is downloaded. Decided by the bytes, never by the name.
_SHOWN = ((b"%PDF-", "application/pdf"), (b"\x89PNG\r\n\x1a\n", "image/png"), (b"\xff\xd8\xff", "image/jpeg"),
          (b"GIF87a", "image/gif"), (b"GIF89a", "image/gif"))


def attachments_schema(limit):
    """The ``attachments`` argument of a mail tool; ``limit`` says how much fits. The fields are those of
    ``whatsapp_send_file``. Their inner shape is checked where they are used (``FileSources``), not written out here: five
    tools of each mail extension carry this text in every agent's start."""
    return {"type": "array", "maxItems": MAX_FILES, "items": schema(
        {"source": {"type": "object"}, "expected_sha256": {"type": "string"}}, ("source", "expected_sha256")),
        "description": 'Files, each with its SHA-256 as whatsapp_send_file takes one. source: {"type": "workspace", "path": '
                       '"exports/… or downloads/…"} or {"type": "document", "document_id"}. ' + limit +
                       " A copy made now is what is sent."}


def complete_attachment_sources(application, ctx, arguments, uow):
    """``complete_references``: a document source that names no project gets the project that holds the document."""
    items = arguments.get("attachments")
    if not items:
        return arguments
    done = [complete_document_source(application, ctx, item, uow) for item in items]
    if all(new is old for new, old in zip(done, items)):
        return arguments
    return {**plain(arguments), "attachments": [plain(item) for item in done]}


def _size(value):
    return f"{value / 1048576:.1f} MiB"


def assembled_bytes(sizes, body):
    """What a mail of this text and these files weighs as the Gmail message the engine builds: a file grows by a little over
    a third (base64 in 76-character lines); the text and the headers get the same and a margin."""
    def encoded(size):
        characters = 4 * ((size + 2) // 3)
        return characters + 2 * ((characters + 75) // 76)
    return sum(encoded(size) + 1024 for size in sizes) + encoded(len(body.encode("utf-8", "replace"))) + 8192


def check_size(files, forwarded, body, *, assembled_limit=None):
    """Refuse a mail the email engine would refuse, before any card: the size and the limit are said."""
    sizes = [item["size"] for item in files] + [int(size or 0) for size in forwarded]
    total = sum(sizes)
    note = " (the forwarded message's own files count)" if forwarded else ""
    if total > MAX_BYTES:
        raise DomainError("validation_error", f"The files of this mail are {_size(total)} together{note}; "
                                              f"the limit is {_size(MAX_BYTES)}. Send fewer or smaller files, or a link.")
    if assembled_limit is not None and assembled_bytes(sizes, body) > assembled_limit:
        raise DomainError("validation_error", f"Assembled, this mail would be {_size(assembled_bytes(sizes, body))}{note}; "
                                              f"Gmail takes {_size(assembled_limit)}, about {_size(assembled_limit * 0.72)} "
                                              "of files. Send fewer or smaller files, or a link.")


class Outbox:
    """The fixed copies of one mail extension, in its private folder (``outbox/<sha256>``, mode 600 in a 700 folder)."""

    def __init__(self, application, private, *, paths=None, domains=None):
        self.private = private
        self.sources = FileSources(_Runtime(application, paths, domains))

    @classmethod
    def of(cls, runtime, extension_id):
        return cls(runtime.application, runtime.extension_private(extension_id), paths=runtime.paths,
                   domains=getattr(runtime, "domains", None))

    def _folder(self, *, create=False):
        try:
            return self.private.folder("outbox", create=create)
        except (DomainError, OSError):
            raise DomainError("file_unavailable", NO_FILE) from None

    def freeze(self, ctx, items, uow):
        """Copy each named file once, in the given order: ``[{filename, content_type, size, sha256}]``. A file that is not
        the caller's to send, differs from ``expected_sha256`` or is too large is refused and nothing of it is kept."""
        if not items:
            return []
        folder, files, total = self._folder(create=True), [], 0
        for item in items:
            authorized = self.sources.authorize(ctx, item["source"], uow)
            name = validate_filename(authorized.filename)
            descriptor, temporary = tempfile.mkstemp(dir=folder, prefix=".proposed-")
            try:
                with os.fdopen(descriptor, "wb") as sink, self.sources.open_source(authorized) as opened:
                    total += opened.size
                    if total > MAX_BYTES:
                        raise DomainError("validation_error", f"The files of this mail are over the limit: {_size(total)} "
                                          f"with {name}; the limit is {_size(MAX_BYTES)}. Send fewer or smaller files, or a link.")
                    copied = opened.copy_to(sink, limit=MAX_BYTES, expected_sha256=item["expected_sha256"])
                    sink.flush()
                    os.fsync(sink.fileno())
                os.replace(temporary, folder / copied.sha256)
            finally:
                if os.path.lexists(temporary):
                    os.unlink(temporary)
            files.append({"filename": name, "content_type": _TYPES.guess_type(name)[0] or "application/octet-stream",
                          "size": copied.size, "sha256": copied.sha256})
        return files

    def read(self, sha256):
        """The bytes of one fixed copy, proven to be the ones its name says."""
        validate_sha256(sha256, "sha256")
        try:
            data = (self._folder() / sha256).read_bytes()
        except OSError:
            data = None
        if data is None or hashlib.sha256(data).hexdigest() != sha256:
            raise DomainError("file_unavailable", NO_FILE)
        return data

    def verify(self, files):
        """Every copy a proposal names is still there with its size; the send proves the digest again."""
        for item in files:
            try:
                size = os.lstat(self._folder() / item["sha256"]).st_size
            except OSError:
                size = None
            if size != item["size"]:
                raise DomainError("file_unavailable", NO_FILE)
            os.utime(self._folder() / item["sha256"])

    def engine_attachments(self, files):
        """The fixed copies as the email engine takes attachments."""
        return [{"filename": item["filename"], "content_type": item["content_type"], "sha256": item["sha256"],
                 "data_base64": base64.b64encode(self.read(item["sha256"])).decode()} for item in files]

    def prune(self, uow, program):
        """Remove old copies that no waiting card and no unfinished job of ``program`` names."""
        try:
            folder = self._folder()
        except DomainError:
            return
        cutoff = time.time() - KEEP_DAYS * 86400
        for path in list(folder.iterdir()):
            try:
                if path.lstat().st_mtime >= cutoff:
                    continue
                named = uow.connection.execute(
                    "SELECT 1 FROM signoffs WHERE state IN ('pending','approved','failed') AND instr(preview_json,?) "
                    "UNION ALL SELECT 1 FROM jobs WHERE kind=? AND state NOT IN ('succeeded','failed','cancelled') "
                    "AND instr(definition_ref_json,?) LIMIT 1", (path.name, program, path.name)).fetchone()
                if named is None:
                    path.unlink()
            except OSError:
                continue


class _Runtime:
    """What ``FileSources`` asks of a runtime."""

    def __init__(self, application, paths, domains):
        self.application, self.paths, self.domains = application, paths, domains


def refuse_inline(arguments):
    """A card made before files were named by source holds typed-in data that nothing sends any more."""
    if any("source" not in item for item in arguments.get("attachments") or ()):
        raise DomainError("revision_conflict", INLINE_GONE)


def job_files(job_values, arguments):
    """The fixed files of one mail job, proven to be the ones its arguments asked for, in the same order."""
    asked = [item.get("expected_sha256") for item in arguments.get("attachments") or ()]
    files = plain((job_values.get("definition_ref_json") or {}).get("mail_files") or [])
    if [item.get("sha256") for item in files] != asked:
        raise DomainError("invalid_plan", "The mail job's files differ from the reviewed ones")
    return files


def owner_route(outbox):
    """``GET …/file?sha256=&name=``: the owner opens exactly the copy that will be sent. Owner dashboard only."""
    async def handle(api, request, actor, request_id):
        import anyio
        from starlette.responses import Response
        from qorqut.file_viewer.service import content_disposition
        if request.headers.get("authorization") is not None:
            raise DomainError("forbidden", "Attached files are opened from the owner's dashboard")
        name = validate_filename(request.query_params.get("name") or "attachment")
        data = await anyio.to_thread.run_sync(outbox().read, request.query_params.get("sha256") or "")
        shown = next((kind for start, kind in _SHOWN if data.startswith(start)), None)
        disposition = content_disposition(name)
        headers = {"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff",
                   "Content-Disposition": disposition.replace("attachment", "inline", 1) if shown else disposition}
        if shown:
            headers["Content-Security-Policy"] = "default-src 'none'" + ("" if shown == "application/pdf" else "; sandbox")
        return Response(data, media_type=shown or "application/octet-stream", headers=headers)
    return handle
