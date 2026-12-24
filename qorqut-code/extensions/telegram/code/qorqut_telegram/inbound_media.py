"""Download and transcribe supported owner attachments before the update batch is stored.

Every provider call stays within the bridge's stop allowance: the poller thread reads the stop flag before each download
and transcription, and waits on a transcription in a short-lived daemon helper. A batch abandoned because of a stop is
never stored, so the offset does not move and Telegram sends the updates again after the next start; files already
written are overwritten then.
"""

from __future__ import annotations

from contextlib import contextmanager
import hashlib
import logging
import os
import re
import threading
import uuid

from qorqut_operations.contracts import DomainError
from qorqut_system import private_files
from qorqut_system.errors import LayerError

from .api import TELEGRAM_DOWNLOAD_LIMIT, TelegramApiError
from .config import AGENT_CHATS

LOGGER = logging.getLogger(__name__)

AUDIO_TYPES = {"audio/webm": "webm", "audio/ogg": "ogg", "audio/mp4": "m4a", "audio/x-m4a": "m4a", "audio/aac": "aac",
               "audio/mpeg": "mp3", "audio/wav": "wav", "audio/x-wav": "wav", "audio/wave": "wav", "audio/flac": "flac"}
EXTENSIONS = {
    "image/jpeg": "jpg", "image/png": "png", "image/webp": "webp", "image/gif": "gif", "image/heic": "heic", "image/heif": "heif",
    "audio/ogg": "ogg", "audio/opus": "opus", "audio/mpeg": "mp3", "audio/mp4": "m4a", "audio/x-m4a": "m4a", "audio/aac": "aac",
    "audio/amr": "amr", "audio/wav": "wav", "audio/x-wav": "wav", "audio/wave": "wav", "audio/webm": "webm", "audio/flac": "flac",
    "video/mp4": "mp4", "video/3gpp": "3gp", "video/quicktime": "mov", "video/webm": "webm", "video/x-matroska": "mkv",
    "application/pdf": "pdf",
}
SAFE_PART = re.compile(r"[A-Za-z0-9._@-]{1,100}")
UNSAFE_NAME = re.compile(r"[^\w. -]", re.UNICODE)


def part(value):
    if SAFE_PART.fullmatch(value) and not value.startswith("."):
        return value
    return "~" + hashlib.sha256(value.encode("utf-8", "surrogatepass")).hexdigest()[:32]


def document_name(value):
    name = UNSAFE_NAME.sub("_", value).strip(" .")
    while len(name.encode("utf-8")) > 120:
        name = name[:-1]
    return name or "file"


def file_name_for(message_part, descriptor):
    if descriptor["kind"] == "photo":
        return message_part + ".jpg"
    if descriptor.get("file_name"):
        return message_part + "-" + document_name(descriptor["file_name"])
    return message_part + "." + EXTENSIONS.get(descriptor.get("mime_type", ""), "bin")


def is_audio(descriptor):
    return descriptor.get("kind") == "audio" or (descriptor.get("kind") == "document"
                                                  and descriptor.get("mime_type", "") in AUDIO_TYPES)


class Downloads:
    def __init__(self, paths):
        self.paths = paths

    @contextmanager
    def folder(self, agent_id, chat_part):
        from qorqut.composition import locations
        try:
            workspace = locations.agent_workspace(self.paths, agent_id)
            parts = workspace.relative_to(self.paths.operations).parts
        except (DomainError, ValueError):
            raise DomainError("file_unavailable", "The file could not be saved") from None
        if not parts or any(name in (".", "..") for name in parts):
            raise DomainError("file_unavailable", "The file could not be saved")
        folder = None
        try:
            folder = private_files.open_folder(self.paths.operations)
            for name in (*parts, "downloads", "telegram", chat_part):
                child = private_files.open_child_folder(folder, name, create=True, sync=False)
                folder.close()
                folder = child
            yield folder, workspace / "downloads" / "telegram" / chat_part
        except (OSError, LayerError):
            raise DomainError("file_unavailable", "The file could not be saved") from None
        finally:
            if folder is not None:
                folder.close()

    @staticmethod
    def write(folder, name, data):
        temporary = ".incoming-" + uuid.uuid4().hex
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


class InboundMedia:
    def __init__(self, bridge):
        self.bridge = bridge

    def _stopping(self):
        stop = getattr(self.bridge, "_stop", None)
        return stop is not None and stop.is_set()

    def fetch(self, items):
        """Handle every attachment of the batch. ``None`` means the bridge stopped, so the batch must not be stored."""
        for item in items:
            descriptors = item.get("media") or []
            if not descriptors or item.get("refused") or item.get("sensitive"):
                continue
            try:
                with self.bridge.read() as uow:
                    chat, reason = self.bridge.inbound.message_route(uow, item)
                if reason or chat.name not in AGENT_CHATS:
                    continue
                for descriptor in descriptors:
                    if self._stopping():
                        return None
                    try:
                        if not self.fetch_one(chat, item, descriptor):
                            return None
                    except Exception:  # noqa: BLE001 - one failed attachment must not stop the batch
                        descriptor["note"] = "download_failed"
            except Exception:  # noqa: BLE001 - a failed media check must not stop the batch
                for descriptor in descriptors:
                    descriptor["note"] = "download_failed"
        return items

    def fetch_one(self, chat, item, descriptor):
        """Handle one attachment. ``False`` means the bridge stopped, so the whole batch is abandoned."""
        if descriptor.get("file_size", 0) > TELEGRAM_DOWNLOAD_LIMIT:
            descriptor["note"] = "too_large"
            return True
        if self._stopping():
            return False
        try:
            info = self.bridge.api.get_file(descriptor["file_id"])
            if info.get("file_size") is not None and info["file_size"] > TELEGRAM_DOWNLOAD_LIMIT:
                descriptor["note"] = "too_large"
                return True
            if self._stopping():
                return False
            data = self.bridge.api.download_file(info["file_path"], TELEGRAM_DOWNLOAD_LIMIT)
            if len(data) > TELEGRAM_DOWNLOAD_LIMIT:
                descriptor["note"] = "too_large"
                return True
        except TelegramApiError as exc:
            descriptor["note"] = "too_large" if exc.local_code == "too_large" else "download_failed"
            return True
        descriptor["size"] = len(data)
        name = file_name_for(part(str(item["message_id"])), descriptor)
        downloads = Downloads(self.bridge.runtime.paths)
        try:
            with downloads.folder(chat.agent_id, part(str(chat.chat_id))) as (folder, directory):
                if descriptor["kind"] != "voice":
                    downloads.write(folder, name, data)
                    descriptor["saved_path"] = str(directory / name)
                if descriptor["kind"] == "voice" or is_audio(descriptor):
                    answer = self.transcribe(data, descriptor.get("mime_type", ""))
                    if answer is None:
                        return False
                    text, note = answer
                    if note:
                        descriptor["note"] = note
                        return True
                    descriptor["transcript"] = text
                    transcript_name = (part(str(item["message_id"])) + ".voice" if descriptor["kind"] == "voice" else name)
                    transcript_name += ".transcript.txt"
                    try:
                        downloads.write(folder, transcript_name, text.encode("utf-8"))
                        descriptor["transcript_path"] = str(directory / transcript_name)
                    except (OSError, LayerError, DomainError):
                        pass
        except (OSError, LayerError, DomainError):
            if descriptor["kind"] == "voice":
                answer = self.transcribe(data, descriptor.get("mime_type", ""))
                if answer is None:
                    return False
                text, note = answer
                if note:
                    descriptor["note"] = note
                else:
                    descriptor["transcript"] = text
            else:
                descriptor["note"] = "not_saved"
        return True

    def transcribe(self, audio, mime_type):
        """Transcribe in a short-lived daemon helper the poller thread waits on, reading the stop flag about once a second.

        ``None`` means the bridge stopped: the helper finishes on its own and its answer is discarded, so a transcription
        that outlives the stop allowance never holds the poller thread back.
        """
        stop = getattr(self.bridge, "_stop", None)
        if stop is not None and stop.is_set():
            return None
        finished, answer = threading.Event(), {}

        def run():
            try:
                answer["value"] = self._transcribe(audio, mime_type)
            except Exception as problem:  # noqa: BLE001 - a transcription failure must not lose the message
                LOGGER.warning("Telegram transcription failed: %s", type(problem).__name__)
                answer["value"] = (None, "failed")
            finally:
                finished.set()

        threading.Thread(target=run, name="telegram-transcription", daemon=True).start()
        # The helper's own event wakes the wait as soon as the answer is ready; the stop flag is read only between waits.
        while not finished.wait(1.0):
            if stop is not None and stop.is_set():
                return None
        return answer["value"]

    def openrouter(self):
        """The owner's OpenRouter connection, or None. OpenRouter is a contract extension: the registry holds its loaded
        instance, and its entry says whether it is set up and in order (``ready``). The entry is read in a short read unit
        that is closed before any audio leaves the process."""
        registry = getattr(self.bridge.runtime, "extension_registry", None)
        loaded = registry.code.get("openrouter") if registry is not None else None
        if loaded is None:
            return None
        try:
            with self.bridge.read() as uow:
                ready = registry.get("openrouter", connection=uow.connection).status == "ready"
        except DomainError:
            return None
        return loaded.extension if ready else None

    def _transcribe(self, audio, mime_type):
        try:
            router = self.openrouter()
            if router is None:
                return None, "not_connected"
            answer = router.transcribe(audio, mime_type.split(";", 1)[0].strip().lower())
        except DomainError as problem:
            LOGGER.warning("Telegram transcription failed: %s (%s)", type(problem).__name__, problem.code)
            return None, "unsupported" if problem.code == "validation_error" else "failed"
        except Exception as problem:  # noqa: BLE001 - a transcription failure must not lose the message
            LOGGER.warning("Telegram transcription failed: %s", type(problem).__name__)
            return None, "failed"
        text = answer.get("text") if isinstance(answer, dict) else None
        if not isinstance(text, str):
            return None, "failed"
        cleaned = "".join(char for char in text if char in "\n\t" or not (ord(char) < 32 or 127 <= ord(char) <= 159))
        return cleaned.strip(), None
