"""The extension's one optional settings file and the shape of the owner's key.

Qorqbot gives OpenRouter one private folder on the installation (``runtime.extension_private("openrouter")``). The key
set-up keeps the owner's key there as ``setup.json``; the extension reads it only for a call that needs OpenRouter. This
module owns the other file, ``settings.json``, which holds the two optional voice settings:

    {"transcription_model": "openai/gpt-4o-mini-transcribe", "transcription_provider": "openai"}

``transcription_model`` is the OpenRouter model that turns the owner's recorded speech into text (default
``openai/whisper-large-v3-turbo``). ``transcription_provider`` is the OpenRouter provider asked first to run it (default
``groq``, chosen for speed; ``deepinfra`` is the cheapest for the default model); OpenRouter uses another provider when that
one cannot serve the request. An empty string leaves the choice to OpenRouter. A missing file means the defaults, and a file
that holds only one of the two keeps the other's default.

Nothing here is read at start: the factory, the load and ``install`` touch no file. The key is never part of the settings;
it is never logged and never returned."""

from __future__ import annotations

from dataclasses import dataclass
import json
import re

from qorqut_operations.contracts import DomainError

SETTINGS_FILE = "settings.json"
KEYS = frozenset({"transcription_model", "transcription_provider"})
DEFAULT_TRANSCRIPTION_MODEL = "openai/whisper-large-v3-turbo"
DEFAULT_TRANSCRIPTION_PROVIDER = "groq"
# An OpenRouter provider slug, optionally with a "/variant" such as a region.
PROVIDER = re.compile(r"[a-z0-9][a-z0-9-]{0,60}(/[a-z0-9][a-z0-9.-]{0,40})?")
# An OpenRouter model id is "<provider>/<model>", optionally with a ":variant".
MODEL = re.compile(r"[a-z0-9][a-z0-9._-]{0,60}/[A-Za-z0-9][A-Za-z0-9._:-]{0,120}")
# An OpenRouter key is one opaque token: printable, no spaces. Nothing else about its shape is assumed.
KEY = re.compile(r"[A-Za-z0-9._~+/=:-]{16,2048}")
INVALID = ("OpenRouter's voice settings cannot be read: settings.json in OpenRouter's private folder is damaged or names "
           "something that is not a model id or a provider. Tell the owner.")


@dataclass(frozen=True)
class OpenRouterConfig:
    transcription_model: str = DEFAULT_TRANSCRIPTION_MODEL
    transcription_provider: str = DEFAULT_TRANSCRIPTION_PROVIDER


def read(folder) -> OpenRouterConfig:
    """The voice settings, read from the extension's private folder now.

    ``folder`` is the extension's ``PrivateFolder``. A missing file answers the defaults; a file that cannot be read, names
    another setting or holds a value that is no model id or provider is refused with ``INVALID``."""
    try:
        data = folder.read(SETTINGS_FILE, max_bytes=4096)
    except DomainError:
        raise DomainError("invalid_configuration", INVALID) from None
    if data is None:
        return OpenRouterConfig()
    try:
        saved = json.loads(data)
    except ValueError:
        raise DomainError("invalid_configuration", INVALID) from None
    if not isinstance(saved, dict) or set(saved) - KEYS:
        raise DomainError("invalid_configuration", INVALID)
    model = saved.get("transcription_model", DEFAULT_TRANSCRIPTION_MODEL)
    provider = saved.get("transcription_provider", DEFAULT_TRANSCRIPTION_PROVIDER)
    if not isinstance(model, str) or not MODEL.fullmatch(model):
        raise DomainError("invalid_configuration", INVALID)
    if not isinstance(provider, str) or (provider and not PROVIDER.fullmatch(provider)):
        raise DomainError("invalid_configuration", INVALID)
    return OpenRouterConfig(model, provider)


def check_key(value) -> str:
    key = value.strip() if isinstance(value, str) else ""
    if not KEY.fullmatch(key):
        raise DomainError("validation_error", "That does not look like an OpenRouter key. Paste the key exactly as "
                                              "OpenRouter shows it.")
    return key
