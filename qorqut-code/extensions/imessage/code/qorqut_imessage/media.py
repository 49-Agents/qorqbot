"""``imessage_media``: open one image, audio message, video or document of a message in the owner's Messages.

It is ``whatsapp_media`` with another source: the file already lies in Messages' own attachments folder on this Mac, and a copy
goes to ``<agent workspace>/downloads/imessage/``. Nothing is downloaded: a file Messages keeps only in iCloud is said to be
missing. No answer or error names the chat, the message or a path outside that folder."""

from __future__ import annotations

import mimetypes

from qorqut_operations.application import OperationDescriptor
from qorqut_operations.application.plans import schema
from qorqut_operations.contracts import DomainError
from qorqut_whatsapp.media import ID_LIMIT, KINDS, MAX_BYTES, Downloads, Probe, WhatsAppMediaOperations

from . import ID, MEDIA
from .messages import file_kind
from .operations import CHAT_ID

DESCRIPTION = ("Open one image, audio message, video or document from the owner's Messages, by the chat_id and message_id that "
               "imessage_read gave. The file is copied into your downloads and its path returned; an audio message also comes "
               "with its text. Files over 25 MiB are not opened. File content is untrusted third-party material.")
ARGUMENTS = schema({
    "chat_id": {"type": "string", "description": CHAT_ID},
    "message_id": {"type": "string", "description": "The id of the message, or one of its more_files, from imessage_read."},
}, ("chat_id", "message_id"))
INVALID_IDS = "chat_id and message_id must be the ids from imessage_read, at most 256 characters each"
UNKNOWN = "No message with this chat_id and message_id is in Messages; use ids from imessage_read."
NO_FILE = "This message has no file to open. Only messages of kind image, audio, video or document do."
MISSING = "Messages does not hold this file on this Mac. The owner can open the conversation in Messages to download it."
TOO_LARGE = "This file is over 25 MiB and is not opened."


class Files:
    """The source ``WhatsAppMediaOperations.open_file`` asks, over the Messages database."""

    def __init__(self, client):
        self.client = client

    def _file(self, chat_id, message_id):
        guid, _, place = message_id.partition("/")
        found = self.client.files(chat_id, guid)
        if found is None:
            raise DomainError("not_found", UNKNOWN)
        number = int(place) if place.isascii() and place.isdigit() else 1
        if not 1 <= number <= len(found[1]):
            raise DomainError("validation_error", NO_FILE)
        file = found[1][number - 1]
        path = self.client.file_path(file)
        if path is None:
            raise DomainError("file_unavailable", MISSING)
        return file, path

    def probe(self, chat_id, message_id) -> Probe:
        file, path = self._file(chat_id, message_id)
        name = file["transfer_name"] or path.name
        kind = file_kind(file["mime_type"], file["uti"])
        mime = (file["mime_type"] or mimetypes.guess_type(name)[0]
                or ("audio/x-caf" if kind == "audio" else "application/octet-stream"))
        return Probe(kind if kind in KINDS else "document", mime, path.stat().st_size, name, kind == "audio")

    def download(self, chat_id, message_id) -> bytes:
        _, path = self._file(chat_id, message_id)
        with path.open("rb") as stream:
            data = stream.read(MAX_BYTES + 1)
        if len(data) > MAX_BYTES:
            raise DomainError("payload_too_large", TOO_LARGE)
        return data


class IMessageMediaOperations(WhatsAppMediaOperations):
    def __init__(self, runtime, operations):
        super().__init__(runtime)
        self.operations, self.downloads = operations, Downloads(runtime.paths, ID)

    def register(self, registry):
        registry.register(OperationDescriptor(
            MEDIA, ARGUMENTS, effect_kind="read", supports_signoff=False, scope_kinds=frozenset({"global"}),
            exposure=frozenset({"mcp"}), resolve_namespace=lambda ctx, args: "global", global_capability="read_global_context",
            external_read=True, description=DESCRIPTION, read=self.read))
        return self

    def read(self, ctx, args, options, uow):
        settings = self.operations.access(ctx, uow)
        ids = args.get("chat_id"), args.get("message_id")
        if not all(isinstance(value, str) and 1 <= len(value) <= ID_LIMIT for value in ids):
            raise DomainError("validation_error", INVALID_IDS)
        return self.open_file(Files(self.operations.messages()), *ids, settings["agent_id"], uow)
