"""``whatsapp_send_file``: propose sending one file from the owner's personal WhatsApp to an existing chat.

The operation sends nothing. It authorizes one source with the core file sources (a workspace file or a registered
document), copies it once into the connector's own private outbox and refuses it unless its SHA-256 equals
``expected_sha256``, checks the kind and the limit of ``send_as`` and freezes the result: the file's name, kind, type, size
and digest, the chat and its display name, the caption and a small thumbnail for an image. That frozen file is what the
owner approves in an ordinary ``internal_change`` Signoff; a changed file, chat or caption needs a new proposal.

An audio file or a voice note cannot carry a caption on WhatsApp, so a proposal that would give one of those a caption is
refused. The owner's revisions may change the caption only, against the same frozen file and recipient.

Approval queues the one job the dispatcher runs (``whatsapp.send``, which accepts a text job and a file job); the program
rechecks the sealed file before handing it to the connector. Limits, the type rules and the thumbnail live in
``media_send.py``; the source authority and its bounded, hashed copy live in ``qorqut.outbound_files``.
"""

from __future__ import annotations

import hashlib
import os
import stat
import time
import uuid
from contextlib import ExitStack, contextmanager
from types import SimpleNamespace as NS

from qorqut_agentic.behavior.tool_help import text as instruction_text

from qorqut.private_files import require_private_directory
from qorqut_system import private_files
from qorqut_system.errors import LayerError
from qorqut_operations.application import OperationDescriptor
from qorqut_operations.application.plans import PlanBuilder, apply_records, prepare_job, schema
from qorqut_operations.contracts import DomainError, FieldChange, PreviewResource, StructuredPreview, plain

from qorqut.background.unconfirmed_send import unconfirmed_send_fields
from qorqut.outbound_files.sources import EXPECTED_SHA256_SCHEMA, SOURCE_SCHEMA, FileSources, complete_document_source
from qorqut.outbound_files.validation import validate_sha256

from . import binding as installation
from . import media_send
from .client import validate_chat_id
from .operations import PROGRAM

OPERATION = "whatsapp_send_file"
PREVIEW_TYPE = "whatsapp_account"
# Titles, summaries and errors never carry the recipient, the file name or the caption; they live only in the Signoff's own
# records.
TITLE = "Send personal WhatsApp file"
DESCRIPTION = instruction_text('file-operations-propose-sending-one-file-from-the-owners')
CAPTIONLESS = ("audio", "voice")
PRUNE_DAYS = 14
PRUNE_SECONDS = PRUNE_DAYS * 24 * 60 * 60
CHAT_UNKNOWN = ("chat_id is not in the owner's WhatsApp chat list; use the exact chat id that whatsapp_read (action chats) "
                "returns. This concerns this chat only: WhatsApp sending itself is set up and working")
NO_FILE = "file no longer available; propose again"
UNAVAILABLE = "The file could not be prepared; propose again"
TEMPORARY = ".proposed-"
READ_FLAGS = os.O_RDONLY | private_files.nonblocking_file_flag()
FILE_KEYS = {"sha256", "name", "kind", "mime", "size"}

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
    """The caption unchanged, or the refusal an audio file or a voice note always gets for a non-empty one."""
    caption = media_send.validate_caption(caption)
    if kind in CAPTIONLESS and caption:
        raise DomainError("validation_error", "WhatsApp audio cannot carry a caption")
    return caption


class Outbox:
    """The connector's private outbox of this installation (``private/extensions/whatsapp/data/outbox``).

    A proposed file is sealed here under its SHA-256, mode 600 in a 700 folder, and the connector's helper opens it by that
    name alone: no path crosses the socket. A copy whose name is already there is kept, so proposing the same file twice keeps
    one snapshot, and its date is refreshed so the clean-up counts from the latest proposal. A job never removes it: one file
    may be proposed to more than one chat. Copies older than 14 days are removed by each new proposal."""

    def __init__(self, paths):
        self.paths = paths

    @contextmanager
    def folder(self, *, create=True):
        """The open outbox folder; it is made privately (0700) when it is missing and ``create`` allows it."""
        directory = installation.outbox_path(self.paths.instance_root)
        opened = None
        try:
            require_private_directory(directory, create=create)
            opened = private_files.open_folder(directory)
        except (OSError, LayerError, DomainError):
            raise _unavailable() from None
        try:
            yield opened
        finally:
            opened.close()

    @staticmethod
    def temporary(folder):
        """An open empty file inside the outbox under a temporary name, and that name."""
        name = TEMPORARY + uuid.uuid4().hex
        return name, private_files.open_entry(folder, name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode=0o600)

    @staticmethod
    def discard(folder, name):
        try:
            private_files.remove_entry(folder, name, missing_ok=True)
        except OSError:
            pass

    def keep(self, folder, temporary, sha256, size):
        """Give the temporary file the name of its digest. A sealed copy of the same size is kept instead."""
        try:
            private_files.rename_entry_exclusive(folder, temporary, sha256)
            private_files.sync_folder(folder)
        except FileExistsError:
            self.discard(folder, temporary)
            if self.size(folder, sha256) != size:
                raise _unavailable() from None
            self.refresh(sha256)
        except OSError:
            self.discard(folder, temporary)
            raise _unavailable() from None

    def refresh(self, sha256):
        """Date an existing sealed copy as just used, so the 14-day clean-up counts from this proposal and not the first.

        The copy itself is kept. A host that cannot set the time leaves the date as it was; the file is still correct."""
        try:
            os.utime(installation.outbox_path(self.paths.instance_root) / sha256, follow_symlinks=False)
        except OSError:
            pass

    @staticmethod
    def size(folder, sha256):
        """The size of the sealed copy, or None when there is no regular file of that name."""
        try:
            info = private_files.stat_entry(folder, sha256)
        except (FileNotFoundError, NotADirectoryError):
            return None
        return info.st_size if stat.S_ISREG(info.st_mode) else None

    def verify(self, sha256, size):
        """Whether the sealed copy is there, regular, of that size and still hashes to its name."""
        try:
            with self.folder(create=False) as folder:
                return self._verify(folder, sha256, size)
        except DomainError:
            return False

    def _verify(self, folder, sha256, size):
        if self.size(folder, sha256) != size:
            return False
        try:
            descriptor = private_files.open_entry(folder, sha256, READ_FLAGS)
        except (FileNotFoundError, NotADirectoryError):
            return False
        try:
            with os.fdopen(descriptor, "rb", closefd=False) as stream:
                return hashlib.file_digest(stream, "sha256").hexdigest() == sha256
        finally:
            os.close(descriptor)

    @staticmethod
    def prune(folder, now=None):
        """Remove regular files older than 14 days, so an interrupted proposal cannot keep a file forever."""
        cutoff = (time.time() if now is None else now) - PRUNE_SECONDS
        try:
            names = list(private_files.walk_entries(folder))
        except OSError:
            return
        for name in names:
            try:
                info = private_files.stat_entry(folder, name)
            except (FileNotFoundError, NotADirectoryError):
                continue
            if stat.S_ISREG(info.st_mode) and info.st_mtime < cutoff:
                try:
                    private_files.remove_entry(folder, name, missing_ok=True)
                except OSError:
                    continue


class WhatsAppFileOperations:
    """The ``whatsapp_send_file`` operation, bound to one ``WhatsAppSendOperations``."""

    def __init__(self, operations):
        self.operations = operations
        self.app, self.paths = operations.app, operations.paths
        self.sources = FileSources(NS(application=self.app, paths=self.paths, domains=getattr(operations, "domains", None)))
        self.outbox = Outbox(self.paths)

    # -- registration -------------------------------------------------------------------------------------------------

    def register(self, registry):
        registry.register(OperationDescriptor(
            OPERATION, ARGUMENTS, effect_kind="compound", supports_signoff=True, scope_kinds={"global"},
            exposure=frozenset({"mcp"}), resolve_namespace=lambda ctx, args: "global", global_capability="read_global_context",
            signoff_category="internal_change", description=DESCRIPTION, complete_references=complete_document_source,
            prepare=self.prepare, apply=self.apply, validate_targets=self.validate_targets, editable_fields=("caption",),
            revise=self.revise, sends=True))
        return self

    # -- preparation: copies and freezes the file, sends nothing ------------------------------------------------------

    def prepare(self, ctx, args, options, uow):
        settings = self.operations._access(ctx, uow)
        self.operations._require_worker(uow)
        args = plain(args)
        validate_chat_id(args["chat_id"])
        kind = _kind(args["send_as"])
        caption = _caption(kind, args.get("caption", ""))
        expected = validate_sha256(args["expected_sha256"])
        client = self.operations.client(settings)
        # Freeze the connector's own account identity now; a later re-pair or rebind cannot send this file elsewhere.
        if client.account()["account_ref"] != settings["account_ref"]:
            raise DomainError("forbidden", "The connected WhatsApp account differs from the installation binding")
        chat = client.chat(args["chat_id"])
        if not chat["known"]:
            raise DomainError("not_found", CHAT_UNKNOWN)
        frozen = self._freeze(ctx, args, kind, expected, caption, uow)
        return self._build(ctx, args, frozen, settings, chat["name"], uow,
                           facts=self.operations.recipient_facts(args["chat_id"]))

    def _freeze(self, ctx, args, kind, expected_sha256, caption, uow):
        """Copy the authorized source once into the outbox under its digest and describe what was sealed."""
        authorized = self.sources.authorize(ctx, args["source"], uow)
        # Open the source first, but keep the folder available for discard if closing the source fails.
        with ExitStack() as outbox, ExitStack() as pending:
            with self.sources.open_source(authorized) as opened:
                folder = outbox.enter_context(self.outbox.folder())
                temporary, descriptor = self.outbox.temporary(folder)
                try:
                    pending.callback(self.outbox.discard, folder, temporary)
                    with os.fdopen(descriptor, "wb", closefd=False) as sink:
                        copied = opened.copy_to(sink, limit=media_send.LIMITS[kind], expected_sha256=expected_sha256)
                        sink.flush()
                        os.fsync(sink.fileno())
                finally:
                    os.close(descriptor)
            mime = self._kind_check(folder, temporary, kind, authorized.filename)
            self.outbox.keep(folder, temporary, copied.sha256, copied.size)
            pending.pop_all()
            thumbnail = self._thumbnail(folder, copied.sha256, kind) if kind == "image" else ""
            self.outbox.prune(folder)
        return {"sha256": copied.sha256, "name": authorized.filename, "kind": kind, "mime": mime, "size": copied.size,
                "thumbnail": thumbnail, "caption": caption}

    @staticmethod
    def _kind_check(folder, name, kind, filename):
        """The type check of one sealed copy; returns the MIME type to send."""
        descriptor = private_files.open_entry(folder, name, READ_FLAGS)
        try:
            with os.fdopen(descriptor, "rb", closefd=False) as stream:
                return media_send.file_kind_check(kind, media_send.mime_for(filename), stream)
        finally:
            os.close(descriptor)

    def _thumbnail(self, folder, sha256, kind):
        descriptor = private_files.open_entry(folder, sha256, READ_FLAGS)
        try:
            with os.fdopen(descriptor, "rb", closefd=False) as stream:
                return media_send.thumbnail(stream.read())
        finally:
            os.close(descriptor)

    def revise(self, ctx, original, changes, uow):
        """A new proposal with the same frozen file and recipient and a new caption."""
        self.validate_targets(ctx, original, uow)
        self.operations._require_worker(uow)
        args = {**plain(original.arguments), "caption": changes["caption"]}
        kind = _kind(args["send_as"])
        preview = self._frozen_fields(original)
        frozen = {key: preview[key] for key in ("sha256", "name", "kind", "mime", "size", "thumbnail")}
        frozen["caption"] = _caption(kind, args["caption"])
        if not self.outbox.verify(frozen["sha256"], frozen["size"]):
            raise _unavailable(NO_FILE)
        return self._build(ctx, args, frozen, self.operations.settings(), preview["chat_name"], uow)

    def _build(self, ctx, args, frozen, settings, chat_name, uow, facts=()):
        builder = PlanBuilder(ctx, OPERATION, plain(args), TITLE, namespace="global", affected_scope={"kind": "global"})
        label = PreviewResource(PREVIEW_TYPE, "personal", "Personal WhatsApp")
        builder.resources.append(label)
        job = {"scope": "global", "account_ref": settings["account_ref"], "chat_id": args["chat_id"],
               "file": {key: frozen[key] for key in ("sha256", "name", "kind", "mime", "size")},
               "caption": frozen["caption"]}
        builder.previews.append(StructuredPreview(label, (
            *unconfirmed_send_fields(uow, PROGRAM, job),
            FieldChange("chat_id", None, args["chat_id"]),
            FieldChange("chat_name", None, chat_name or "(not available)"),
            FieldChange("file_name", None, frozen["name"]),
            FieldChange("file_kind", None, frozen["kind"]),
            FieldChange("file_mime", None, frozen["mime"]),
            FieldChange("file_size", None, frozen["size"]),
            FieldChange("file_sha256", None, frozen["sha256"]),
            FieldChange("caption", None, frozen["caption"]),
            FieldChange("thumbnail", None, frozen["thumbnail"]))))
        for fact in facts:
            builder.fact(*fact)
        builder.effects.append(
            f"After approval, sends exactly this file (SHA-256 {frozen['sha256'][:12]}) to exactly this chat from the "
            "owner's personal WhatsApp. Delivery and reading are not confirmed.")
        shown = (len(builder.resources), len(builder.previews), len(builder.effects))
        prepare_job(builder, uow, PROGRAM, job, programs=self.operations.programs,
                    definition_extra={OPERATION: {"operation": OPERATION, "agent_id": ctx.principal_id}})
        # The exact job stays in the plan's changes (it is what approval applies), but the owner reviews the file, not the
        # queue row: drop the automatic job presentation (arguments, principals, definition digest) and its effect line.
        del builder.resources[shown[0]:], builder.previews[shown[1]:], builder.effects[shown[2]:]
        return builder.build()

    # -- approval: recheck, then queue the exact job ------------------------------------------------------------------

    @staticmethod
    def _preview(plan):
        """The frozen preview fields of this plan, by path."""
        value = plain(plan.preview)
        changes = [change for change in (value.get("changes") or []) if isinstance(change, dict)
                   and change.get("kind") == "structured"
                   and (change.get("resource") or {}).get("resource_type") == PREVIEW_TYPE]
        if len(changes) != 1 or not isinstance(changes[0].get("fields"), list):
            raise DomainError("invalid_plan", "Prepared WhatsApp file send is invalid")
        return {field["path"]: field["after"] for field in changes[0]["fields"] if isinstance(field, dict)}

    def _frozen_fields(self, plan):
        """The frozen file, recipient and preview facts of one prepared plan."""
        preview = self._preview(plan)
        try:
            return {"chat_name": preview["chat_name"], "sha256": preview["file_sha256"], "name": preview["file_name"],
                    "kind": preview["file_kind"], "mime": preview["file_mime"], "size": preview["file_size"],
                    "thumbnail": preview["thumbnail"]}
        except KeyError:
            raise DomainError("invalid_plan", "Prepared WhatsApp file send is invalid") from None

    def validate_targets(self, ctx, plan, uow):
        settings = self.operations._access(ctx, uow)
        values = plain(self.operations._job_change(plan).values)
        job = values.get("arguments_json") or {}
        args = plain(plan.arguments)
        preview = self._preview(plan)
        frozen = self._frozen_fields(plan)
        expected = {"sha256": args.get("expected_sha256"), "name": frozen["name"], "kind": args.get("send_as"),
                    "mime": frozen["mime"], "size": frozen["size"]}
        if (values.get("kind") != PROGRAM or job.get("account_ref") != settings["account_ref"]
                or job.get("chat_id") != args.get("chat_id") or preview.get("chat_id") != args.get("chat_id")
                or job.get("file") != expected or job.get("caption", "") != args.get("caption", "")):
            raise DomainError("forbidden", "The personal WhatsApp installation changed since this proposal; propose again")

    def apply(self, ctx, plan, uow):
        self.validate_targets(ctx, plan, uow)
        apply_records(ctx, plan, uow)
        return {"job_id": self.operations._job_change(plan).resource.resource_id}


def validate_job_file(value):
    """The job's ``file`` object when it is exactly the closed shape this module writes, else ``validation_error``."""
    if not isinstance(value, dict) or set(value) != FILE_KEYS:
        raise DomainError("invalid_plan", "WhatsApp file send job is malformed")
    if (not isinstance(value["sha256"], str) or not isinstance(value["name"], str) or not isinstance(value["mime"], str)
            or value["kind"] not in media_send.LIMITS or type(value["size"]) is not int or value["size"] < 1):
        raise DomainError("invalid_plan", "WhatsApp file send job is malformed")
    validate_sha256(value["sha256"], "sha256")
    return value


__all__ = ["ARGUMENTS", "DESCRIPTION", "Outbox", "WhatsAppFileOperations", "validate_job_file"]