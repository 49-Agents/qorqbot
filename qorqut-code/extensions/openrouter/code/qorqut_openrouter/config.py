from __future__ import annotations

from dataclasses import dataclass
import json
import re

from qorqut_operations.contracts import DomainError

SETTINGS_FILE = "settings.json"
KEYS = frozenset({"transcription_model", "transcription_provider"})
DEFAULT_TRANSCRIPTION_MODEL = "openai/whisper-large-v3-turbo"
DEFAULT_TRANSCRIPTION_PROVIDER = "groq"
# A provider slug with an optional "/variant"; a model id is "<provider>/<model>[:variant]".
PROVIDER = re.compile(r"[a-z0-9][a-z0-9-]{0,60}(/[a-z0-9][a-z0-9.-]{0,40})?")
MODEL = re.compile(r"[a-z0-9][a-z0-9._-]{0,60}/[A-Za-z0-9][A-Za-z0-9._:-]{0,120}")
KEY = re.compile(r"[A-Za-z0-9._~+/=:-]{16,2048}")
INVALID = ("OpenRouter's voice settings cannot be read: settings.json in OpenRouter's private folder is damaged or names "
           "something that is not a model id or a provider. Tell the owner.")


@dataclass(frozen=True)
class OpenRouterConfig:
    transcription_model: str = DEFAULT_TRANSCRIPTION_MODEL
    transcription_provider: str = DEFAULT_TRANSCRIPTION_PROVIDER  # "" leaves the choice to OpenRouter


def read(folder) -> OpenRouterConfig:
    """Reads the PrivateFolder now; a missing file or member means the default."""
    try:
        data = folder.read(SETTINGS_FILE, max_bytes=4096)
    except DomainError:
        saved = None
    else:
        try:
            saved = {} if data is None else json.loads(data)
        except ValueError:
            saved = None
    if isinstance(saved, dict) and not set(saved) - KEYS:
        chosen = OpenRouterConfig(**saved)
        model, provider = chosen.transcription_model, chosen.transcription_provider
        if (isinstance(model, str) and MODEL.fullmatch(model)
                and isinstance(provider, str) and (not provider or PROVIDER.fullmatch(provider))):
            return chosen
    raise DomainError("invalid_configuration", INVALID)


def check_key(value) -> str:
    key = value.strip() if isinstance(value, str) else ""
    if not KEY.fullmatch(key):
        raise DomainError("validation_error", "That does not look like an OpenRouter key. Paste the key exactly as "
                                              "OpenRouter shows it.")
    return key
