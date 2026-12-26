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
from .store import is_control, stopping

LOGGER = logging.getLogger(__name__)
AUDIO_TYPES = {"audio/webm": "webm", "audio/ogg": "ogg", "audio/mp4": "m4a", "audio/x-m4a": "m4a", "audio/aac": "aac",
               "audio/mpeg": "mp3", "audio/wav": "wav", "audio/x-wav": "wav", "audio/wave": "wav", "audio/flac": "flac"}
EXTENSIONS = {**AUDIO_TYPES, "audio/opus": "opus", "audio/amr": "amr", "image/jpeg": "jpg", "image/png": "png", "image/webp": "webp",
              "image/gif": "gif", "image/heic": "heic", "image/heif": "heif", "video/mp4": "mp4", "video/3gpp": "3gp",
              "video/quicktime": "mov", "video/webm": "webm", "video/x-matroska": "mkv", "application/pdf": "pdf"}


def part(value):
    if re.fullmatch("[A-Za-z0-9_@-][A-Za-z0-9._@-]{0,99}", value):
        return value
    return "~" + hashlib.sha256(value.encode("utf-8", "surrogatepass")).hexdigest()[:32]


def document_name(value):
    name = re.sub(r"[^\w. -]", "_", value).strip(" .")
    return name.encode("utf-8")[:120].decode("utf-8", "ignore") or "file"


def is_audio(descriptor):
    kind = descriptor.get("kind")
    return kind == "audio" or kind == "document" and descriptor.get("mime_type", "") in AUDIO_TYPES


class Downloads:
    def __init__(self, paths):
        self.paths = paths

    @contextmanager
    def folder(self, agent_id, chat_part):
        """Yields the open folder and its path; each step below the operations root refuses a link."""
        from qorqut.composition import locations
        folder = None
        try:
            workspace = locations.agent_workspace(self.paths, agent_id)
            parts = workspace.relative_to(self.paths.operations).parts
            if not parts or {".", ".."} & set(parts):
                raise ValueError
        except (DomainError, ValueError):
            raise self._unavailable() from None
        try:
            folder = private_files.open_folder(self.paths.operations)
            for name in (*parts, "downloads", "telegram", chat_part):
                parent, folder = folder, private_files.open_child_folder(folder, name, create=True, sync=False)
                parent.close()
            yield folder, workspace / "downloads" / "telegram" / chat_part
        except (OSError, LayerError):
            raise self._unavailable() from None
        finally:
            if folder is not None:
                folder.close()

    @staticmethod
    def _unavailable():
        return DomainError("file_unavailable", "The file could not be saved")

    @staticmethod
    def write(folder, name, data):
        temporary = f".incoming-{uuid.uuid4().hex}"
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

    def fetch(self, items):
        """Writes each outcome into its descriptor. None means the bridge is stopping and the batch must not be stored."""
        for item in items:
            descriptors = item.get("media") or []
            if not descriptors or item.get("refused") or item.get("sensitive"):
                continue
            try:
                with self.bridge.read() as uow:
                    chat, reason = self.bridge.inbound.message_route(uow, item)
                wanted = not reason and chat.name in AGENT_CHATS
            except Exception:
                for descriptor in descriptors:
                    descriptor["note"] = "download_failed"
                continue
            for descriptor in descriptors if wanted else ():
                try:
                    if stopping(self.bridge) or not self.fetch_one(chat, item, descriptor):
                        return None
                except Exception:
                    descriptor["note"] = "download_failed"
        return items

    def fetch_one(self, chat, item, descriptor):
        """False means the bridge is stopping."""
        if descriptor.get("file_size", 0) > TELEGRAM_DOWNLOAD_LIMIT:
            descriptor["note"] = "too_large"
            return True
        if stopping(self.bridge):
            return False
        try:
            info = self.bridge.api.get_file(descriptor["file_id"])
            data = None
            if (info.get("file_size") or 0) <= TELEGRAM_DOWNLOAD_LIMIT:
                if stopping(self.bridge):
                    return False
                data = self.bridge.api.download_file(info["file_path"], TELEGRAM_DOWNLOAD_LIMIT)
            if data is None or len(data) > TELEGRAM_DOWNLOAD_LIMIT:
                descriptor["note"] = "too_large"
                return True
        except TelegramApiError as exc:
            descriptor["note"] = "too_large" if exc.local_code == "too_large" else "download_failed"
            return True
        descriptor["size"] = len(data)
        voice, message_part = descriptor["kind"] == "voice", part(str(item["message_id"]))
        if descriptor["kind"] == "photo":
            name = message_part + ".jpg"
        elif descriptor.get("file_name"):
            name = f"{message_part}-{document_name(descriptor['file_name'])}"
        else:
            name = f"{message_part}.{'voice' if voice else EXTENSIONS.get(descriptor.get('mime_type', ''), 'bin')}"
        downloads = Downloads(self.bridge.runtime.paths)
        try:
            with downloads.folder(chat.agent_id, part(str(chat.chat_id))) as (folder, directory):
                if not voice:
                    downloads.write(folder, name, data)
                    descriptor["saved_path"] = str(directory / name)
                    if not is_audio(descriptor):
                        return True
                if not self._listen(descriptor, data):
                    return False
                if "transcript" in descriptor:
                    name += ".transcript.txt"
                    try:
                        downloads.write(folder, name, descriptor["transcript"].encode("utf-8"))
                        descriptor["transcript_path"] = str(directory / name)
                    except (OSError, LayerError, DomainError):
                        pass
        except (OSError, LayerError, DomainError):
            if voice:
                return self._listen(descriptor, data)
            descriptor["note"] = "not_saved"
        return True

    def _listen(self, descriptor, data):
        answer = self.transcribe(data, descriptor.get("mime_type", ""))
        if answer is None:
            return False
        key, value = ("note", answer[1]) if answer[1] else ("transcript", answer[0])
        descriptor[key] = value
        return True

    def transcribe(self, audio, mime_type):
        """``(text, note)``, or None when the bridge is stopping: the helper thread then ends on its own."""
        if stopping(self.bridge):
            return None
        finished, answer = threading.Event(), [(None, "failed")]

        def run():
            try:
                answer[0] = self._transcribe(audio, mime_type)
            except Exception as problem:
                code = f" ({problem.code})" if isinstance(problem, DomainError) else ""
                LOGGER.warning("Telegram transcription failed: %s%s", type(problem).__name__, code)
                if isinstance(problem, DomainError) and problem.code == "validation_error":
                    answer[0] = None, "unsupported"
            finally:
                finished.set()
        threading.Thread(target=run, name="telegram-transcription", daemon=True).start()
        while not finished.wait(1.0):
            if stopping(self.bridge):
                return None
        return answer[0]

    def openrouter(self):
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
        router = self.openrouter()
        if router is None:
            return None, "not_connected"
        answer = router.transcribe(audio, mime_type.split(";", 1)[0].strip().lower())
        text = answer.get("text") if isinstance(answer, dict) else None
        if not isinstance(text, str):
            return None, "failed"
        return "".join(char for char in text if char in "\n\t" or not is_control(char)).strip(), None
