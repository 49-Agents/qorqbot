from __future__ import annotations

import hashlib
import http.client
import json
import os
import re
import stat
import uuid
from contextlib import closing, contextmanager
from dataclasses import dataclass
from urllib.parse import unquote, urlencode

from qorqut_agentic.behavior.tool_help import text as instruction_text
from qorqut_operations.application.plans import schema
from qorqut_operations.contracts import DomainError, PolicyDecision
from qorqut_system import private_files
from qorqut_system.errors import LayerError

from . import binding as installation
from . import privacy
from .client import UnixConnection
from .operations import NOT_SET_UP, read_tool, require_bound_ordubashy

OPERATION = "whatsapp_media"
# A frozen test pins the line numbers of the DESCRIPTION and message_id instruction keys below.
MAX_BYTES = 25 * 1024 * 1024
ID_LIMIT = 256
PROBE_TIMEOUT = 10
DOWNLOAD_TIMEOUT = 90  # the helper stops a download after 60 s
TRANSCRIPT_LIMIT = 1024 * 1024
TRANSCRIPT = ".transcript.txt"
KINDS = frozenset({"image", "audio", "video", "document"})
NOT_SAVED = "The file could not be saved in your downloads"
INVALID_ANSWER = "The personal WhatsApp reader returned an invalid answer"

# Fixed refusals; none may carry anything the helper said.
UNAVAILABLE = ("The personal WhatsApp reader is not available right now. Try again in a moment; if it stays this way, tell "
               "the owner to check WhatsApp in Settings > Connections.")
INVALID_IDS = "chat_id and message_id must be the ids from whatsapp_read, at most 256 characters each"

DESCRIPTION = instruction_text('media-open-one-whatsapp-image-voice-note-audio-file')
ARGUMENTS = schema({
    "chat_id": {"type": "string", "description": instruction_text('operations-exact-chat-id-from-whatsapp-read-never-a')},
    "message_id": {"type": "string", "description": instruction_text('media-the-id-of-the-message-to-open-from')},
}, ("chat_id", "message_id"))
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
    "image/jpeg": "jpg", "image/png": "png", "image/webp": "webp", "image/gif": "gif", "image/heic": "heic",
    "image/heif": "heif", "audio/ogg": "ogg", "audio/opus": "opus", "audio/mpeg": "mp3", "audio/mp4": "m4a",
    "audio/x-m4a": "m4a", "audio/aac": "aac", "audio/amr": "amr", "audio/wav": "wav", "audio/x-wav": "wav",
    "audio/wave": "wav", "audio/webm": "webm", "audio/flac": "flac", "audio/x-caf": "caf", "video/mp4": "mp4",
    "video/3gpp": "3gp", "video/quicktime": "mov", "video/webm": "webm", "video/x-matroska": "mkv",
    "application/pdf": "pdf",
}
SAFE_PART = re.compile(r"[A-Za-z0-9._@-]{1,100}")
MIME = re.compile(r"[A-Za-z0-9][A-Za-z0-9!#$&^_.+-]*/[A-Za-z0-9][A-Za-z0-9!#$&^_.+-]*(; ?[A-Za-z0-9_-]+=[A-Za-z0-9._+-]+)*", re.ASCII)
UNSAFE_NAME = re.compile(r"[^\w. -]")
READ_FLAGS = os.O_RDONLY | private_files.nonblocking_file_flag()


def part(value: str) -> str:
    if SAFE_PART.fullmatch(value) and not value.startswith("."):
        return value
    return "~" + hashlib.sha256(value.encode("utf-8", "surrogatepass")).hexdigest()[:32]


def document_name(value: str) -> str:
    name = UNSAFE_NAME.sub("_", value).strip(" .")
    while len(name.encode("utf-8")) > 120:
        name = name[:-1]
    return name or "file"


def _essence(mime_type: str) -> str:
    return mime_type.split(";", 1)[0].strip().lower()


@dataclass(frozen=True)
class Probe:
    kind: str
    mime_type: str
    size: int | None
    file_name: str
    voice: bool


class Reader:

    def __init__(self, socket):
        self.socket = socket

    def _exchange(self, method, chat_id, message_id, timeout, limit):
        path = "/media?" + urlencode({"chat_id": chat_id, "id": message_id})
        with closing(UnixConnection(self.socket, timeout)) as connection:
            try:
                connection.connect()
                connection.request(method, path)
                reply = connection.getresponse()
                body = reply.read(limit + 1) if method != "HEAD" else b""
            except (OSError, http.client.HTTPException):
                raise DomainError("operation_unavailable", UNAVAILABLE) from None
            headers = {name.lower(): value for name, value in reply.getheaders()}
        if reply.status == 200:
            return headers, body
        reason = headers.get("x-whatsapp-reason")
        if reason is None:
            try:
                reason = json.loads(body).get("reason")
            except (ValueError, AttributeError):
                pass
        if not isinstance(reason, str) or reason not in REFUSALS:
            raise DomainError("external_result_invalid", INVALID_ANSWER)
        raise DomainError(*REFUSALS[reason])

    def probe(self, chat_id, message_id) -> Probe:
        headers, _ = self._exchange("HEAD", chat_id, message_id, PROBE_TIMEOUT, 0)
        kind, mime = headers.get("x-whatsapp-kind"), headers.get("content-type", "")
        length = headers.get("content-length")
        name = unquote(headers.get("x-whatsapp-file-name", ""))
        if kind not in KINDS or len(name) > 255 or (length is not None
                                                     and not (length.isascii() and length.isdigit())):
            raise DomainError("external_result_invalid", INVALID_ANSWER)
        return Probe(kind, mime if MIME.fullmatch(mime) else "application/octet-stream",
                     None if length is None else int(length), name, headers.get("x-whatsapp-voice") == "1")

    def download(self, chat_id, message_id) -> bytes:
        _, body = self._exchange("GET", chat_id, message_id, DOWNLOAD_TIMEOUT, MAX_BYTES)
        if len(body) > MAX_BYTES:
            raise DomainError(*REFUSALS["too_large"])
        return body


@contextmanager
def _saved(folder, name):
    """(descriptor, size) of a saved file; size is None unless it is a regular file."""
    try:
        descriptor = private_files.open_entry(folder, name, READ_FLAGS)
    except FileNotFoundError:
        yield None, None
        return
    try:
        info = os.fstat(descriptor)
        yield descriptor, info.st_size if stat.S_ISREG(info.st_mode) else None
    finally:
        os.close(descriptor)


class Downloads:
    """<agent workspace>/downloads/<source>/<chat>/, walked from the operations root without following links."""

    def __init__(self, paths, source="whatsapp"):
        self.paths, self.source = paths, source

    def location(self, agent_id):
        from qorqut.composition import locations
        try:
            workspace = locations.agent_workspace(self.paths, agent_id)
            parts = workspace.relative_to(self.paths.operations).parts
        except (DomainError, ValueError):
            parts = ()
        if not parts or {".", ".."}.intersection(parts):
            raise DomainError("file_unavailable", NOT_SAVED)
        return workspace, parts

    def _walk(self, names, create):
        folder = private_files.open_folder(self.paths.operations)
        try:
            for name in names:
                child = private_files.open_child_folder(folder, name, create=create, sync=False)
                folder.close()
                folder = child
        except BaseException:
            folder.close()
            raise
        return folder

    @contextmanager
    def folder(self, agent_id, chat_part):
        workspace, parts = self.location(agent_id)
        try:
            with closing(self._walk((*parts, "downloads", self.source, chat_part), True)) as folder:
                yield folder, workspace / "downloads" / self.source / chat_part
        except (OSError, LayerError):
            raise DomainError("file_unavailable", NOT_SAVED) from None

    def purge(self, agent_id, chat_ids):
        try:
            _, parts = self.location(agent_id)
        except DomainError:
            return
        try:
            folder = self._walk((*parts, "downloads", self.source), False)
        except (OSError, LayerError):
            return
        with closing(folder):
            for chat_id in chat_ids:
                private_files.remove_tree(folder, part(chat_id), ignore_errors=True)
            private_files.sync_folder(folder)

    @staticmethod
    def size(folder, name):
        with _saved(folder, name) as (_, size):
            return size

    @staticmethod
    def read(folder, name, limit):
        with _saved(folder, name) as (descriptor, size):
            if size is None or size > limit:
                return None
            with os.fdopen(descriptor, "rb", closefd=False) as stream:
                return stream.read(limit + 1)[:limit]

    @staticmethod
    def write(folder, name, data):
        temporary = ".incoming-" + uuid.uuid4().hex
        descriptor = private_files.open_entry(folder, temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode=0o600)
        try:
            with os.fdopen(descriptor, "wb") as stream:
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
        registry.register(read_tool(OPERATION, ARGUMENTS, DESCRIPTION, self.read))
        return self

    def binding(self):
        return installation.load_binding(self.paths.instance_root)

    def access(self, ctx, uow):
        return require_bound_ordubashy(self.app, ctx, uow, self.binding, subject="Opening personal WhatsApp files",
                                       not_set_up=NOT_SET_UP)

    def read(self, ctx, args, options, uow):
        value = self.access(ctx, uow)
        chat_id, message_id = args.get("chat_id"), args.get("message_id")
        if not all(isinstance(item, str) and 1 <= len(item) <= ID_LIMIT for item in (chat_id, message_id)):
            raise DomainError("validation_error", INVALID_IDS)
        if not installation.linked(self.paths.instance_root):
            raise DomainError("operation_unavailable", NOT_SET_UP)
        if chat_id in privacy.rule_ids(privacy.read(self.paths.instance_root), privacy.PRIVATE_MODES):
            raise DomainError(*REFUSALS["not_found"])  # a private chat answers like an unknown one
        return self.open_file(self.reader_factory(value["socket"]), chat_id, message_id, value["agent_id"], uow)

    def open_file(self, reader, chat_id, message_id, agent_id, uow):
        probe = reader.probe(chat_id, message_id)
        document = probe.kind == "document" and probe.file_name
        name = part(message_id) + ("-" + document_name(probe.file_name) if document
                                   else "." + EXTENSIONS.get(_essence(probe.mime_type), "bin"))
        downloads = self.downloads
        with downloads.folder(agent_id, part(chat_id)) as (folder, directory):
            size, data = downloads.size(folder, name), None
            if probe.size is None or size != probe.size:  # only here is WhatsApp contacted
                data = reader.download(chat_id, message_id)
                downloads.write(folder, name, data)
                size = len(data)
            result = {"kind": probe.kind, "mime_type": probe.mime_type, "size": size}
            if document:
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
        saved = downloads.read(folder, name + TRANSCRIPT, TRANSCRIPT_LIMIT)
        if saved is not None:
            return {"transcript": saved.decode("utf-8", "replace")}
        audio = data if data is not None else downloads.read(folder, name, MAX_BYTES)
        text, note = self.transcribe(audio, probe.mime_type, uow) if audio is not None else (None, "failed")
        if text is None:
            return {"transcript_note": TRANSCRIPT_NOTES[note]}
        try:
            downloads.write(folder, name + TRANSCRIPT, text.encode("utf-8"))
        except (OSError, LayerError):
            pass
        return {"transcript": text}

    def openrouter(self, uow):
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
        try:
            router = self.openrouter(uow)
            if router is None:
                return None, "not_connected"
            answer = router.transcribe(audio, _essence(mime_type))
        except DomainError as problem:
            return None, "unsupported" if problem.code == "validation_error" else "failed"
        except Exception:  # a failed transcription must not cost the saved file
            return None, "failed"
        text = answer.get("text") if isinstance(answer, dict) else None
        return (text.strip(), None) if isinstance(text, str) else (None, "failed")


def policy(name, defaults, overrides, registry, *, role_id, scope, resolve):
    """Role only: discovery asks in project scope first; operation and handler limit it to the global agent."""
    return None if role_id == "ordubashy" else PolicyDecision("deny", "whatsapp_media_ordubashy_only")
