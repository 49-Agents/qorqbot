"""The OpenRouter extension: ``qorqut_openrouter.extension:create``.

OpenRouter (openrouter.ai) is a hosted gateway to models from many providers behind one key the owner pays for. This
extension keeps the owner's own key and uses it for one thing: voice input, where the owner's recorded speech is sent to
OpenRouter and comes back as text for the Chat composer. It gives Qorqbot one Global read for the coordinator,
``openrouter_status``, and one owner route for the dashboard, ``transcribe``.

OpenRouter follows the extension contract (``docs/EXTENSION-CONTRACT.md``): it is one built-in folder, and it gives Qorqbot
only its tool, its install, its key set-up (with a sign-in) and its owner route. Qorqbot supplies the card, the private
folder and the checks every owner route gets. The owner signs in with OpenRouter on the card (its own sign-in page, with a
one-time code traded for a key by this service) or pastes a key there, or Ordubashy hands one in with ``extensions_setup``;
``KeySetup`` checks it with OpenRouter and keeps it in ``setup.json`` in OpenRouter's private folder. The two optional voice
settings live beside it in ``settings.json``. Each owner uses their own OpenRouter account; nothing is resold or shared.

The factory and ``install`` read no key and no settings file, start nothing and contact nothing.
"""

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
SAVED_KEY_INVALID = ("The saved OpenRouter key is not valid; the owner connects OpenRouter again in Settings, Connections")
CANNOT_RETURN = ("Signing in with OpenRouter works when this dashboard is opened on this computer or over https. Paste an "
                 "OpenRouter key here instead.")


def challenge(verifier: str) -> str:
    """The S256 code challenge of a PKCE verifier."""
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")


def can_return_to(origin: str) -> bool:
    """Whether OpenRouter can send the owner's browser back to this dashboard address: one opened on this computer, or
    one served over https."""
    parts = urlsplit(origin)
    return parts.scheme == "https" or (parts.scheme == "http" and (parts.hostname or "") in LOCAL_HOSTS)


class SignIn:
    """The sign-in adapter of the key set-up (``KeySetup(..., sign_in=...)``): signing in with OpenRouter, the PKCE way.

    ``start`` makes a verifier that stays in this process (``KeySetup`` keeps it, in memory only, as the open sign-in) and
    answers the OpenRouter address the owner's browser opens, which carries only the verifier's challenge. OpenRouter sends the
    browser back to the dashboard at ``return_url`` with a one-time code, and ``finish`` trades the code and the verifier for
    the owner's key. A code from any other sign-in fails at OpenRouter because its challenge does not match. The key it
    brings is checked and saved by ``KeySetup`` exactly as a pasted one is."""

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
    id = ID

    def __init__(self, *, client=None, clock=None):
        self.client = client or OpenRouterClient()
        self.clock = clock or time.monotonic
        self.sign_in = SignIn(self)
        self.folder = self.handler = self.operations = None

    # -- declarations ----------------------------------------------------------------------------------------------
    def catalog(self):
        return (CatalogContribution(ID, entries=operations.catalog_entries()),)

    def owner_routes(self):
        return (OwnerRoute("POST", ("root", "extensions", ID, "transcribe"), transcribe_route(self)),)

    # -- runtime wiring --------------------------------------------------------------------------------------------
    def install(self, runtime):
        self.folder = runtime.extension_private(ID)
        self.handler = KeySetup(self.folder, FIELDS, self.check, sign_in=self.sign_in, clock=self.clock)
        self.operations = operations.OpenRouterOperations(runtime, self).register(runtime.registry)

    def setup_handler(self):
        return self.handler

    # -- the owner's key ---------------------------------------------------------------------------------------------
    def check(self, values) -> None:
        """Ask OpenRouter whether it accepts the key. Nothing is saved here; ``KeySetup`` writes it on acceptance.

        A key that is not the shape of a key never reaches OpenRouter. OpenRouter refuses a wrong key here, before anything
        is saved; one it cannot be asked about keeps its own sentence, so the owner is not told that a good key was wrong."""
        self.client.key_info(settings.check_key(values.get("key")))

    def key(self) -> str | None:
        """The saved key, stripped, or None when the owner has not connected. A set-up file that is not private or does not
        fit is refused, never used."""
        saved = self.handler.values()
        if saved is None:
            return None
        key = saved["key"].strip()
        if not settings.KEY.fullmatch(key):
            raise DomainError("operation_unavailable", SAVED_KEY_INVALID)
        return key

    # -- voice input -------------------------------------------------------------------------------------------------
    def transcribe(self, audio: bytes, media_type: str, language=None) -> dict:
        """The text of one recording, made by OpenRouter with the owner's key and the model in ``settings.json`` (the
        defaults without it). Nothing is kept."""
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


def _answer(api, data, request_id):
    from qorqut_operations.contracts import OperationResult
    from qorqut.transport.http import response
    result = response(OperationResult.ok(data, request_id=request_id), statuses=api.statuses)
    result.headers["Cache-Control"] = "private, no-store"
    return result


def transcribe_route(extension):
    """Turn one recording from the owner's dashboard into text. The request body is the recording itself, its
    ``Content-Type`` the kind of audio; ``?language=`` optionally names the spoken language.

    Qorqbot runs an owner route of a contract extension only for the human installation owner, with no ``Authorization``
    header, once the extension is ready; the check is made here too, so the route is the owner's alone however it is mounted."""
    async def handle(api, request, actor, request_id):
        import anyio
        from qorqut.transport.http import check_body_length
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
        return _answer(api, data, request_id)
    return handle


def create(config=None, **injected):
    """The declaration. OpenRouter takes no configuration (its voice settings are a private file, read at a call), as the
    contract's example extensions do; a configuration entry left over from an older installation is refused rather than
    ignored. ``injected`` is the Python-only test transport (``client``, ``clock``); a start passes none."""
    if config:
        raise DomainError("invalid_installation", "OpenRouter takes no configuration in the extension list; its voice "
                                                  "settings are in settings.json in its private folder.")
    return OpenRouter(**injected)
