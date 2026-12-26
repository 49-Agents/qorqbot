"""``whatsapp_media``: open one image, voice note, audio file, video or document from the owner's personal WhatsApp.

A read for the configured Global Ordubashy, with no Signoff: it changes nothing on WhatsApp. The helper keeps each media
message's download details privately (``native/media.go``) and downloads nothing until a message is opened here. Opening asks
the helper's read socket twice at most: a probe (the index checks and a description of the file, no WhatsApp traffic), and,
only when the file is not already saved with the indexed size, the download. The file lands in the agent's own folder,
``<workspace>/downloads/whatsapp/<chat>/<message>.<extension>``, where Ordubashy reads it as he reads a chat upload.

An audio message is also turned into text with the owner's OpenRouter connection, once: the text is saved beside the file and
reused on every later open. A view-once or disappearing message is never opened; the helper refuses it and the answer says
it is there and can only be seen on the phone.

No answer or error names the chat, the message, the file name or the file's content: every failure is a fixed sentence."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import http.client
import json
import os
import re
import stat
import uuid
from urllib.parse import unquote, urlencode

from qorqut_agentic.behavior.tool_help import text as instruction_text

from qorqut_operations.application import OperationDescriptor
from qorqut_operations.application.plans import schema
from qorqut_operations.contracts import DomainError, PolicyDecision
from qorqut_system import private_files
from qorqut_system.errors import LayerError

from . import binding as installation
from . import privacy
from .client import _UnixConnection
from .operations import NOT_SET_UP, require_bound_ordubashy

OPERATION = "whatsapp_media"
DESCRIPTION = instruction_text('media-open-one-whatsapp-image-voice-note-audio-file')
ARGUMENTS = schema({
    "chat_id": {"type": "string", "description": instruction_text('operations-exact-chat-id-from-whatsapp-read-never-a')},
    "message_id": {"type": "string", "description": instruction_text('media-the-id-of-the-message-to-open-from')},
}, ("chat_id", "message_id"))

MAX_BYTES = 25 * 1024 * 1024
ID_LIMIT = 256            # the same limit as whatsapp_read
PROBE_TIMEOUT = 10
DOWNLOAD_TIMEOUT = 90     # the helper stops a download after 60 seconds; this waits a little longer and then reads the file
TRANSCRIPT_LIMIT = 1024 * 1024
KINDS = frozenset({"image", "audio", "video", "document"})

# Fixed refusals. None of them carries the chat, the message, a file name or anything the helper said.
UNAVAILABLE = ("The personal WhatsApp reader is not available right now. Try again in a moment; if it stays this way, tell "
               "the owner to check WhatsApp in Settings > Connections.")
INVALID_IDS = "chat_id and message_id must be the ids from whatsapp_read, at most 256 characters each"
NOT_SAVED = "The file could not be saved in your downloads"
INVALID_ANSWER = "The personal WhatsApp reader returned an invalid answer"
REFUSALS = {
    "invalid": ("validation_error", INVALID_IDS),
    "not_found": ("not_found", "No message with this chat_id and message_id is in the WhatsApp index; use ids from whatsapp_read."),
    "hidden": ("forbidden", "This is a view-once or disappearing message. Its content is never shown here; tell the owner it is "
                            "there and that it can only be seen on the phone."),
    "no_media": ("validation_error", "This message has no file to open. Only messages of kind image, audio, video or document do."),
    "no_details": ("operation_unavailable", "This message arrived before WhatsApp files could be opened here; it can only be seen "
                                            "on the phone.\nUse whatsapp_read action sent with this chat_id and kind to find a reusable copy."),
    "too_large": ("payload_too_large", "This file is over 25 MiB and is not downloaded."),
    "gone": ("file_unavailable", "WhatsApp no longer has this file; it can only be seen on the phone."),
    "unavailable": ("operation_unavailable", UNAVAILABLE),
}
TRANSCRIPT_NOTES = {
    "not_connected": "Not transcribed: connect OpenRouter in Settings, Connections.",
    "unsupported": "Not transcribed: this kind of audio is not supported.",
    "failed": "Not transcribed: OpenRouter did not return text. Open the message again later.",
}

EXTENSIONS = {
    "image/jpeg": "jpg", "image/png": "png", "image/webp": "webp", "image/gif": "gif", "image/heic": "heic", "image/heif": "heif",
    "audio/ogg": "ogg", "audio/opus": "opus", "audio/mpeg": "mp3", "audio/mp4": "m4a", "audio/x-m4a": "m4a", "audio/aac": "aac",
    "audio/amr": "amr", "audio/wav": "wav", "audio/x-wav": "wav", "audio/wave": "wav", "audio/webm": "webm", "audio/flac": "flac",
    "audio/x-caf": "caf",
    "video/mp4": "mp4", "video/3gpp": "3gp", "video/quicktime": "mov", "video/webm": "webm", "video/x-matroska": "mkv",
    "application/pdf": "pdf",
}
SAFE_PART = re.compile(r"[A-Za-z0-9._@-]{1,100}")
MIME = re.compile(r"[A-Za-z0-9][A-Za-z0-9!#$&^_.+-]*/[A-Za-z0-9][A-Za-z0-9!#$&^_.+-]*(; ?[A-Za-z0-9_-]+=[A-Za-z0-9._+-]+)*", re.ASCII)
UNSAFE_NAME = re.compile(r"[^\w. -]", re.UNICODE)
TEMPORARY = ".incoming-"
READ = os.O_RDONLY | private_files.nonblocking_file_flag()


def part(value: str) -> str:
    """A filesystem-safe form of an id: letters, digits and ``. _ @ -`` as they are, anything else (or a name that starts with
    a dot) replaced by a hash. Ids come from third parties and are never trusted as a path."""
    if SAFE_PART.fullmatch(value) and not value.startswith("."):
        return value
    return "~" + hashlib.sha256(value.encode("utf-8", "surrogatepass")).hexdigest()[:32]


def document_name(value: str) -> str:
    """A sender's document name kept as plain text: no separators, controls or leading dots, at most 120 bytes."""
    name = UNSAFE_NAME.sub("_", value).strip(" .")
    while len(name.encode("utf-8")) > 120:
        name = name[:-1]
    return name or "file"


def file_name_for(message_part: str, probe) -> str:
    if probe.kind == "document" and probe.file_name:
        return message_part + "-" + document_name(probe.file_name)
    return message_part + "." + EXTENSIONS.get(probe.mime_type.split(";", 1)[0].strip().lower(), "bin")


@dataclass(frozen=True)
class Probe:
    """What the helper says about one message's file without downloading it."""
    kind: str
    mime_type: str
    size: int | None
    file_name: str
    voice: bool


class Reader:
    """The helper's read socket, for the one route this operation uses. Every failure is a fixed DomainError."""

    def __init__(self, socket):
        self.socket = socket

    def exchange(self, method, chat_id, message_id, *, timeout, limit):
        """One request: ``(status, headers, body)``. The socket is reached through the helper's private path; nothing
        else is sent."""
        path = "/media?" + urlencode({"chat_id": chat_id, "id": message_id})
        connection = _UnixConnection(self.socket, timeout)
        try:
            try:
                connection.connect()
            except OSError:
                raise DomainError("operation_unavailable", UNAVAILABLE) from None
            try:
                connection.request(method, path)
                reply = connection.getresponse()
                body = reply.read(limit + 1) if method != "HEAD" else b""
            except (OSError, http.client.HTTPException):
                raise DomainError("operation_unavailable", UNAVAILABLE) from None
            return reply.status, {name.lower(): value for name, value in reply.getheaders()}, body
        finally:
            connection.close()

    @staticmethod
    def refusal(status, headers, body):
        reason = headers.get("x-whatsapp-reason")
        if reason is None:
            try:
                reason = json.loads(body).get("reason")
            except (ValueError, AttributeError):
                reason = None
        if not isinstance(reason, str) or reason not in REFUSALS:
            raise DomainError("external_result_invalid", INVALID_ANSWER)
        raise DomainError(*REFUSALS[reason])

    def probe(self, chat_id, message_id) -> Probe:
        status, headers, body = self.exchange("HEAD", chat_id, message_id, timeout=PROBE_TIMEOUT, limit=0)
        if status != 200:
            self.refusal(status, headers, body)
        kind = headers.get("x-whatsapp-kind")
        mime = headers.get("content-type", "")
        length = headers.get("content-length")
        name = unquote(headers.get("x-whatsapp-file-name", ""))
        if kind not in KINDS or len(name) > 255 or (length is not None and not (length.isascii() and length.isdigit())):
            raise DomainError("external_result_invalid", INVALID_ANSWER)
        return Probe(kind, mime if MIME.fullmatch(mime) else "application/octet-stream",
                     int(length) if length is not None else None, name, headers.get("x-whatsapp-voice") == "1")

    def download(self, chat_id, message_id) -> bytes:
        status, headers, body = self.exchange("GET", chat_id, message_id, timeout=DOWNLOAD_TIMEOUT, limit=MAX_BYTES)
        if status != 200:
            self.refusal(status, headers, body)
        if len(body) > MAX_BYTES:
            raise DomainError(*REFUSALS["too_large"])
        return body


class Downloads:
    """``<agent workspace>/downloads/<source>/<chat>/`` of one agent, where ``source`` is ``whatsapp`` or ``imessage``,
    reached through the system layer: one walk from the operations root, a link anywhere on the way refused, a missing
    folder made private, a file written under a temporary name and then renamed into place. Nothing is created until the
    first save."""

    def __init__(self, paths, source="whatsapp"):
        self.paths, self.source = paths, source

    def location(self, agent_id):
        from qorqut.composition import locations
        try:
            workspace = locations.agent_workspace(self.paths, agent_id)
            parts = workspace.relative_to(self.paths.operations).parts
        except (DomainError, ValueError):
            raise DomainError("file_unavailable", NOT_SAVED) from None
        if not parts or any(item in (".", "..") for item in parts):
            raise DomainError("file_unavailable", NOT_SAVED)
        return workspace, parts

    @contextmanager
    def folder(self, agent_id, chat_part):
        """The open folder of one chat, and its absolute path."""
        workspace, parts = self.location(agent_id)
        folder = None
        try:
            folder = private_files.open_folder(self.paths.operations)
            for name in (*parts, "downloads", self.source, chat_part):
                child = private_files.open_child_folder(folder, name, create=True, sync=False)
                folder.close()
                folder = child
            yield folder, workspace / "downloads" / self.source / chat_part
        except (OSError, LayerError):
            raise DomainError("file_unavailable", NOT_SAVED) from None
        finally:
            if folder is not None:
                folder.close()

    def purge(self, agent_id, chat_ids):
        """Remove ``downloads/<source>/<part(id)>/`` with everything it holds for each id (a transcript saved beside a
        file goes with it). A missing folder is fine and nothing is created; every step is relative to an open folder,
        so a link is never followed."""
        try:
            _, parts = self.location(agent_id)
        except DomainError:
            return
        folder = None
        try:
            folder = private_files.open_folder(self.paths.operations)
            for name in (*parts, "downloads", self.source):
                child = private_files.open_child_folder(folder, name, create=False, sync=False)
                folder.close()
                folder = child
        except (OSError, LayerError):
            if folder is not None:
                folder.close()
            return              # this agent never downloaded a WhatsApp file
        try:
            for chat_id in chat_ids:
                private_files.remove_tree(folder, part(chat_id), ignore_errors=True)
            private_files.sync_folder(folder)
        finally:
            folder.close()

    @staticmethod
    def size(folder, name):
        """The size of a saved regular file, or None when there is none."""
        try:
            fd = private_files.open_entry(folder, name, READ)
        except FileNotFoundError:
            return None
        try:
            info = os.fstat(fd)
            return info.st_size if stat.S_ISREG(info.st_mode) else None
        finally:
            os.close(fd)

    @staticmethod
    def read(folder, name, limit):
        """A saved regular file's content (at most ``limit`` bytes), or None when there is none."""
        try:
            fd = private_files.open_entry(folder, name, READ)
        except FileNotFoundError:
            return None
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
                return None
            with os.fdopen(fd, "rb", closefd=False) as stream:
                return stream.read(limit + 1)[:limit]
        finally:
            os.close(fd)

    @staticmethod
    def write(folder, name, data):
        """Write ``data`` privately (mode 0600) under a temporary name and rename it over ``name``."""
        temporary = TEMPORARY + uuid.uuid4().hex
        fd = private_files.open_entry(folder, temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode=0o600)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            private_files.rename_entry(folder, temporary, name)
            private_files.sync_folder(folder)
        finally:
            private_files.remove_entry(folder, temporary, missing_ok=True)


class WhatsAppMediaOperations:
    def __init__(self, runtime, *, reader_factory=Reader):
        self.runtime, self.reader_factory = runtime, reader_factory
        self.app, self.paths = runtime.application, runtime.paths
        self.downloads = Downloads(self.paths)

    def register(self, registry):
        registry.register(OperationDescriptor(
            OPERATION, ARGUMENTS, effect_kind="read", supports_signoff=False, scope_kinds=frozenset({"global"}),
            exposure=frozenset({"mcp"}), resolve_namespace=lambda ctx, args: "global", global_capability="read_global_context",
            external_read=True, description=DESCRIPTION, read=self.read))
        return self

    def binding(self):
        """The validated installation binding (version 1 or 2), or None when the reader is not installed."""
        return installation.load_binding(self.paths.instance_root)

    def access(self, ctx, uow):
        """Exactly the bound, active, Global, non-delegated Ordubashy (the check ``whatsapp_send`` uses), on any version of
        the binding: opening a file is a read and needs no sending set up."""
        return require_bound_ordubashy(self.app, ctx, uow, self.binding, subject="Opening personal WhatsApp files",
                                       not_set_up=NOT_SET_UP)

    def read(self, ctx, args, options, uow):
        value = self.access(ctx, uow)
        chat_id, message_id = args.get("chat_id"), args.get("message_id")
        if (not isinstance(chat_id, str) or not isinstance(message_id, str) or not 1 <= len(chat_id) <= ID_LIMIT
                or not 1 <= len(message_id) <= ID_LIMIT):
            raise DomainError("validation_error", INVALID_IDS)
        if not installation.linked(self.paths.instance_root):
            raise DomainError("operation_unavailable", NOT_SET_UP)
        if chat_id in privacy.rule_ids(privacy.read(self.paths.instance_root), privacy.PRIVATE_MODES):
            # A hidden or send-only chat is as good as an unknown one here: the same sentence the helper answers when it
            # lists no such message, and nothing is downloaded or made for it.
            raise DomainError(*REFUSALS["not_found"])
        return self.open_file(self.reader_factory(value["socket"]), chat_id, message_id, value["agent_id"], uow)

    def open_file(self, reader, chat_id, message_id, agent_id, uow):
        """Save one message's file, unless it is saved already, and describe it. ``reader`` answers ``probe`` and
        ``download``."""
        probe = reader.probe(chat_id, message_id)
        name = file_name_for(part(message_id), probe)
        downloads = self.downloads
        with downloads.folder(agent_id, part(chat_id)) as (folder, directory):
            size = downloads.size(folder, name)
            data = None
            if probe.size is None or size != probe.size:
                # No file of the indexed size is saved yet: this is the one place WhatsApp is contacted.
                data = reader.download(chat_id, message_id)
                downloads.write(folder, name, data)
                size = len(data)
            result = {"kind": probe.kind, "mime_type": probe.mime_type, "size": size}
            if probe.kind == "document" and probe.file_name:
                result["file_name"] = probe.file_name
            if probe.kind == "audio":
                result["voice"] = probe.voice
            path = directory / name
            result.update(path=str(path), reference=self.reference(name, path))
            if probe.kind == "audio":
                result.update(self.transcript(downloads, folder, name, data, probe, uow))
        return result

    @staticmethod
    def reference(name, path):
        from qorqut.file_viewer.paths import escape_label
        return f"[{escape_label(name)}](<{path}>)"

    def transcript(self, downloads, folder, name, data, probe, uow):
        """``{"transcript": text}`` or ``{"transcript_note": why not}``. The text is made once and saved beside the file; a
        later open reads it back and does not ask OpenRouter again."""
        saved = downloads.read(folder, name + ".transcript.txt", TRANSCRIPT_LIMIT)
        if saved is not None:
            return {"transcript": saved.decode("utf-8", "replace")}
        audio = data if data is not None else downloads.read(folder, name, MAX_BYTES)
        text, note = self.transcribe(audio, probe.mime_type, uow) if audio is not None else (None, "failed")
        if text is None:
            return {"transcript_note": TRANSCRIPT_NOTES[note]}
        try:
            downloads.write(folder, name + ".transcript.txt", text.encode("utf-8"))
        except (OSError, LayerError):
            pass                  # the text is still returned; it is made again on the next open
        return {"transcript": text}

    def openrouter(self, uow):
        """The owner's OpenRouter connection, or None. OpenRouter is a contract extension: the registry holds its loaded
        instance, and its entry says whether it is set up and in order (``ready``), read on the caller's connection."""
        registry = getattr(self.runtime, "extension_registry", None)
        loaded = registry.code.get("openrouter") if registry is not None else None
        if loaded is None:
            return None
        try:
            ready = registry.get("openrouter", connection=uow.connection).status == "ready"
        except DomainError:
            return None
        return loaded.extension if ready else None

    def transcribe(self, audio, mime_type, uow):
        """``(text, None)`` or ``(None, reason)``. A missing, unready or failing OpenRouter never loses the file."""
        try:
            router = self.openrouter(uow)
            if router is None:
                return None, "not_connected"
            answer = router.transcribe(audio, mime_type.split(";", 1)[0].strip().lower())
        except DomainError as problem:
            return None, "unsupported" if problem.code == "validation_error" else "failed"
        except Exception:         # noqa: BLE001 - a failed transcription must not take the saved file away from the answer
            return None, "failed"
        text = answer.get("text") if isinstance(answer, dict) else None
        return (text.strip(), None) if isinstance(text, str) else (None, "failed")


def policy(name, defaults, overrides, registry, *, role_id, scope, resolve):
    """Before any override: the tool exists for Ordubashy only. For him the ordinary policy decides (allowed, unless the owner
    denies it in the agent's settings). Only the role is checked here: tool discovery evaluates the project rule first, so a
    Global-only test would hide the tool from him. The operation's scope list and the handler still limit it to the exact
    configured Global agent."""
    if role_id == "ordubashy":
        return None
    return PolicyDecision("deny", "whatsapp_media_ordubashy_only")
