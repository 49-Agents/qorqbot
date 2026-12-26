from __future__ import annotations

import hashlib
import os
import stat
import time
import uuid
from contextlib import ExitStack, closing, contextmanager, suppress
from types import SimpleNamespace

from qorqut.outbound_files.sources import EXPECTED_SHA256_SCHEMA, SOURCE_SCHEMA, FileSources, complete_document_source
from qorqut.outbound_files.validation import validate_sha256
from qorqut.private_files import require_private_directory
from qorqut_agentic.behavior.tool_help import text as instruction_text
from qorqut_operations.application.plans import schema
from qorqut_operations.contracts import DomainError, plain
from qorqut_system import private_files
from qorqut_system.errors import LayerError

from . import binding as installation
from . import media_send
from .client import validate_chat_id
from .operations import CHANGED, PREVIEW_TYPE, PROGRAM, signoff_send

OPERATION = "whatsapp_send_file"
TITLE = "Send personal WhatsApp file"
DESCRIPTION = instruction_text('file-operations-propose-sending-one-file-from-the-owners')
PRUNE_SECONDS = 14 * 24 * 60 * 60
NO_FILE = "file no longer available; propose again"
UNAVAILABLE = "The file could not be prepared; propose again"
READ_FLAGS = os.O_RDONLY | private_files.nonblocking_file_flag()
FILE_KEYS = {"sha256", "name", "kind", "mime", "size"}
# frozen key -> preview field path, in the card's order
FROZEN = {"name": "file_name", "kind": "file_kind", "mime": "file_mime", "size": "file_size", "sha256": "file_sha256",
          "caption": "caption", "thumbnail": "thumbnail"}

ARGUMENTS = schema({
    "chat_id": {"type": "string", "description": instruction_text('operations-exact-chat-id-from-whatsapp-read-never-a')},
    "source": SOURCE_SCHEMA,
    "expected_sha256": EXPECTED_SHA256_SCHEMA,
    "send_as": {"enum": list(media_send.KINDS), "description": instruction_text('file-operations-what-the-file-is-which-fixes-its-limit')},
    "caption": {"type": "string", "maxLength": media_send.CAPTION_MAX,
                "description": instruction_text('media-operations-optional-plain-text-caption-at-most-1024')},
}, ("chat_id", "source", "expected_sha256", "send_as"))


def _unavailable(message=UNAVAILABLE):
    return DomainError("file_unavailable", message)


def _kind(value):
    if value not in media_send.LIMITS:
        raise DomainError("validation_error", f"send_as must be one of {', '.join(media_send.KINDS)}")
    return value


def _caption(kind, caption):
    caption = media_send.validate_caption(caption)
    if caption and kind in ("audio", "voice"):
        raise DomainError("validation_error", "WhatsApp audio cannot carry a caption")
    return caption


def file_sources(operations):
    return FileSources(SimpleNamespace(application=operations.app, paths=operations.paths,
                                       domains=getattr(operations, "domains", None)))


@contextmanager
def _reading(folder, name):
    descriptor = private_files.open_entry(folder, name, READ_FLAGS)
    try:
        with os.fdopen(descriptor, "rb", closefd=False) as stream:
            yield stream
    finally:
        os.close(descriptor)


class Outbox:
    """Sealed copies named by SHA-256, which the helper opens by that name alone; jobs never remove them."""

    def __init__(self, paths):
        self.paths = paths

    @contextmanager
    def folder(self, *, create=True):
        directory = installation.outbox_path(self.paths.instance_root)
        try:
            require_private_directory(directory, create=create)
            opened = private_files.open_folder(directory)
        except (OSError, LayerError, DomainError):
            raise _unavailable() from None
        with closing(opened):
            yield opened

    @staticmethod
    def temporary(folder):
        """(name, descriptor) of a new empty file."""
        name = ".proposed-" + uuid.uuid4().hex
        return name, private_files.open_entry(folder, name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode=0o600)

    @staticmethod
    def discard(folder, name):
        with suppress(OSError):
            private_files.remove_entry(folder, name, missing_ok=True)

    def keep(self, folder, temporary, sha256, size):
        try:
            private_files.rename_entry_exclusive(folder, temporary, sha256)
            private_files.sync_folder(folder)
        except OSError as problem:
            self.discard(folder, temporary)
            if not isinstance(problem, FileExistsError) or self.size(folder, sha256) != size:
                raise _unavailable() from None
            # Redate the kept copy so pruning counts from this proposal.
            with suppress(OSError):
                os.utime(installation.outbox_path(self.paths.instance_root) / sha256, follow_symlinks=False)

    @staticmethod
    def size(folder, sha256):
        try:
            info = private_files.stat_entry(folder, sha256)
        except (FileNotFoundError, NotADirectoryError):
            return None
        return info.st_size if stat.S_ISREG(info.st_mode) else None

    def verify(self, sha256, size):
        try:
            with self.folder(create=False) as folder:
                if self.size(folder, sha256) != size:
                    return False
                with _reading(folder, sha256) as stream:
                    return hashlib.file_digest(stream, "sha256").hexdigest() == sha256
        except (FileNotFoundError, NotADirectoryError, DomainError):
            return False

    @staticmethod
    def prune(folder, now=None):
        cutoff = (time.time() if now is None else now) - PRUNE_SECONDS
        try:
            names = list(private_files.walk_entries(folder))
        except OSError:
            return
        for name in names:
            with suppress(FileNotFoundError, NotADirectoryError):
                info = private_files.stat_entry(folder, name)
                if stat.S_ISREG(info.st_mode) and info.st_mtime < cutoff:
                    with suppress(OSError):
                        private_files.remove_entry(folder, name, missing_ok=True)


class WhatsAppFileOperations:
    def __init__(self, operations):
        self.operations = operations
        self.app, self.paths = operations.app, operations.paths
        self.sources = file_sources(operations)
        self.outbox = Outbox(self.paths)

    def register(self, registry):
        registry.register(signoff_send(self, OPERATION, ARGUMENTS, DESCRIPTION, "caption",
                                       complete_references=complete_document_source))
        return self

    def prepare(self, ctx, args, options, uow):
        settings = self.operations._access(ctx, uow)
        self.operations._require_worker(uow)
        args = plain(args)
        validate_chat_id(args["chat_id"])
        kind = _kind(args["send_as"])
        caption = _caption(kind, args.get("caption", ""))
        expected = validate_sha256(args["expected_sha256"])
        chat_name = self.operations._verified_chat(settings, args["chat_id"])
        frozen = self._freeze(ctx, args, kind, expected, caption, uow)
        return self._build(ctx, args, frozen, settings, chat_name, uow,
                           facts=self.operations.recipient_facts(args["chat_id"]))

    def _freeze(self, ctx, args, kind, expected_sha256, caption, uow):
        authorized = self.sources.authorize(ctx, args["source"], uow)
        # The folder outlives the source, so a failing close of the source still discards the temporary.
        with ExitStack() as cleanup:
            with self.sources.open_source(authorized) as opened:
                folder = cleanup.enter_context(self.outbox.folder())
                temporary, descriptor = self.outbox.temporary(folder)
                cleanup.callback(self.outbox.discard, folder, temporary)  # a no-op once renamed
                try:
                    with os.fdopen(descriptor, "wb", closefd=False) as sink:
                        copied = opened.copy_to(sink, limit=media_send.LIMITS[kind], expected_sha256=expected_sha256)
                        sink.flush()
                        os.fsync(sink.fileno())
                finally:
                    os.close(descriptor)
            with _reading(folder, temporary) as stream:
                mime = media_send.file_kind_check(kind, media_send.mime_for(authorized.filename), stream)
            self.outbox.keep(folder, temporary, copied.sha256, copied.size)
            thumbnail = ""
            if kind == "image":
                with _reading(folder, copied.sha256) as stream:
                    thumbnail = media_send.thumbnail(stream.read())
            self.outbox.prune(folder)
        return {"sha256": copied.sha256, "name": authorized.filename, "kind": kind, "mime": mime, "size": copied.size,
                "thumbnail": thumbnail, "caption": caption}

    def revise(self, ctx, original, changes, uow):
        self.validate_targets(ctx, original, uow)
        self.operations._require_worker(uow)
        args = {**plain(original.arguments), "caption": changes["caption"]}
        kind = _kind(args["send_as"])
        frozen = self._preview(original)[1]
        frozen["caption"] = _caption(kind, args["caption"])
        if not self.outbox.verify(frozen["sha256"], frozen["size"]):
            raise _unavailable(NO_FILE)
        return self._build(ctx, args, frozen, self.operations.settings(), frozen["chat_name"], uow)

    def _build(self, ctx, args, frozen, settings, chat_name, uow, facts=()):
        job = {"scope": "global", "account_ref": settings["account_ref"], "chat_id": args["chat_id"],
               "file": {key: frozen[key] for key in ("sha256", "name", "kind", "mime", "size")},
               "caption": frozen["caption"]}
        fields = {path: frozen[key] for key, path in FROZEN.items()}
        effect = (f"After approval, sends exactly this file (SHA-256 {frozen['sha256'][:12]}) to exactly this chat "
                  "from the owner's personal WhatsApp. Delivery and reading are not confirmed.")
        return self.operations._plan(ctx, uow, OPERATION, args, TITLE, job, chat_name, fields, effect, facts)

    @staticmethod
    def _preview(plan):
        changes = [change for change in plain(plan.preview).get("changes") or []
                   if isinstance(change, dict) and change.get("kind") == "structured"
                   and (change.get("resource") or {}).get("resource_type") == PREVIEW_TYPE]
        if len(changes) == 1 and isinstance(changes[0].get("fields"), list):
            shown = {field["path"]: field["after"] for field in changes[0]["fields"] if isinstance(field, dict)}
            paths = {**FROZEN, "chat_name": "chat_name"}
            if {*paths.values()} <= shown.keys():
                return shown, {key: shown[path] for key, path in paths.items()}
        raise DomainError("invalid_plan", "Prepared WhatsApp file send is invalid")

    def validate_targets(self, ctx, plan, uow):
        settings = self.operations._access(ctx, uow)
        values = plain(self.operations._job(plan).values)
        job = values.get("arguments_json") or {}
        args = plain(plan.arguments)
        shown, frozen = self._preview(plan)
        file = {"sha256": args.get("expected_sha256"), "name": frozen["name"], "kind": args.get("send_as"),
                "mime": frozen["mime"], "size": frozen["size"]}
        if (values.get("kind") != PROGRAM or job.get("account_ref") != settings["account_ref"]
                or job.get("chat_id") != args.get("chat_id") or shown.get("chat_id") != args.get("chat_id")
                or job.get("file") != file or job.get("caption", "") != args.get("caption", "")):
            raise DomainError("forbidden", CHANGED)

    def apply(self, ctx, plan, uow):
        self.validate_targets(ctx, plan, uow)
        return self.operations._queue(ctx, plan, uow)


def validate_job_file(value):
    if (not isinstance(value, dict) or value.keys() != FILE_KEYS
            or not all(isinstance(value[key], str) for key in ("sha256", "name", "mime"))
            or value["kind"] not in media_send.LIMITS or type(value["size"]) is not int or value["size"] < 1):
        raise DomainError("invalid_plan", "WhatsApp file send job is malformed")
    validate_sha256(value["sha256"], "sha256")
    return value
