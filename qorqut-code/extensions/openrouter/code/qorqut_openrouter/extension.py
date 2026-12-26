from __future__ import annotations

import base64
import hashlib
import secrets
import time
from urllib.parse import urlencode, urlsplit

from qorqut_operations.application.catalog import CatalogContribution
from qorqut_operations.contracts import DomainError

from qorqut.extension_contract import SetupField
from qorqut.extension_setup import KeySetup
from qorqut.extensions import Extension, OwnerRoute

from . import config as settings
from . import operations
from .client import AUDIO_TYPES, BASE, OpenRouterClient

ID = "openrouter"
FIELDS = (SetupField("key", "OpenRouter key", True),)
KEY_LABEL = "Qorqbot"
MAX_RECORDING_BYTES = 20 * 1024 * 1024
LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
LANGUAGE_LETTERS = frozenset("abcdefghijklmnopqrstuvwxyz")
NOT_SET_UP = "Voice input needs OpenRouter. Connect it in Settings, Connections."
SAVED_KEY_INVALID = "The saved OpenRouter key is not valid; the owner connects OpenRouter again in Settings, Connections"
CANNOT_RETURN = ("Signing in with OpenRouter works when this dashboard is opened on this computer or over https. Paste an "
                 "OpenRouter key here instead.")


def challenge(verifier: str) -> str:
    """PKCE S256."""
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")


def can_return_to(origin: str) -> bool:
    parts = urlsplit(origin)
    return parts.scheme == "https" or (parts.scheme == "http" and (parts.hostname or "") in LOCAL_HOSTS)


class SignIn:
    """The sign_in adapter of KeySetup, which holds start()'s verifier in memory until finish()."""

    def __init__(self, extension):
        self.extension = extension

    def start(self, return_url: str):
        if not can_return_to(return_url):
            raise DomainError("operation_unavailable", CANNOT_RETURN)
        verifier = secrets.token_urlsafe(48)
        query = urlencode({"callback_url": return_url, "code_challenge": challenge(verifier),
                           "code_challenge_method": "S256", "key_label": KEY_LABEL})
        return f"{BASE}/auth?{query}", verifier

    def finish(self, code: str, pending: str, return_url: str) -> dict:
        return {"key": settings.check_key(self.extension.client.exchange(code, pending))}


class OpenRouter(Extension):
    """Construction and install() read no key or settings file and contact nothing."""

    id = ID

    def __init__(self, *, client=None, clock=None):
        self.client = client or OpenRouterClient()
        self.clock = clock or time.monotonic
        self.sign_in = SignIn(self)
        self.folder = self.handler = self.operations = None

    def catalog(self):
        return (CatalogContribution(ID, entries=operations.catalog_entries()),)

    def owner_routes(self):
        return (OwnerRoute("POST", ("root", "extensions", ID, "transcribe"), transcribe_route(self)),)

    def install(self, runtime):
        self.folder = runtime.extension_private(ID)
        self.handler = KeySetup(self.folder, FIELDS, self.check, sign_in=self.sign_in, clock=self.clock)
        self.operations = operations.OpenRouterOperations(runtime, self).register(runtime.registry)

    def setup_handler(self):
        return self.handler

    def check(self, values) -> None:
        """Raises unless OpenRouter accepts the key; KeySetup does the saving."""
        self.client.key_info(settings.check_key(values.get("key")))

    def key(self) -> str | None:
        """None when not connected."""
        saved = self.handler.values()
        if saved is None:
            return None
        key = saved["key"].strip()
        if not settings.KEY.fullmatch(key):
            raise DomainError("operation_unavailable", SAVED_KEY_INVALID)
        return key

    def transcribe(self, audio: bytes, media_type: str, language=None) -> dict:
        if media_type not in AUDIO_TYPES:
            raise DomainError("validation_error", "This kind of recording is not supported")
        if not audio:
            raise DomainError("validation_error", "The recording is empty")
        if language is not None and not (2 <= len(language) <= 3 and set(language) <= LANGUAGE_LETTERS):
            raise DomainError("validation_error", "language is a two or three letter language code")
        key = self.key()
        if key is None:
            raise DomainError("operation_unavailable", NOT_SET_UP)
        chosen = settings.read(self.folder)
        answer = self.client.transcribe(key, audio, media_type=media_type, model=chosen.transcription_model,
                                        language=language, provider=chosen.transcription_provider)
        return {"text": answer["text"], "cost_usd": answer["cost_usd"]}


def transcribe_route(extension):
    """Owner-only handler: the body is the recording, Content-Type its audio kind, ?language= optional."""
    async def handle(api, request, actor, request_id):
        import anyio
        from qorqut_operations.contracts import OperationResult
        from qorqut.transport.http import check_body_length, response
        await anyio.to_thread.run_sync(lambda: api.require_installation_owner(
            request, actor, headers="OpenRouter is set up from the owner's dashboard",
            others="Only the installation owner can use OpenRouter here"))
        check_body_length(request, MAX_RECORDING_BYTES)
        media_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        audio = bytearray()
        async for part in request.stream():
            audio.extend(part)
            if len(audio) > MAX_RECORDING_BYTES:
                raise DomainError("payload_too_large", "The recording is too long. Record a shorter message.")
        language = request.query_params.get("language") or None
        data = await anyio.to_thread.run_sync(lambda: extension.transcribe(bytes(audio), media_type, language))
        result = response(OperationResult.ok(data, request_id=request_id), statuses=api.statuses)
        result.headers["Cache-Control"] = "private, no-store"
        return result
    return handle


def create(config=None, **injected):
    """injected (client, clock) is for tests."""
    if config:
        raise DomainError("invalid_installation", "OpenRouter takes no configuration in the extension list; its voice "
                                                  "settings are in settings.json in its private folder.")
    return OpenRouter(**injected)
