from __future__ import annotations

from contextlib import suppress
from dataclasses import dataclass
import json
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, Request, build_opener
import uuid

from qorqut_operations.contracts import DomainError

BASE = "https://openrouter.ai"
AGENT = "Qorqbot"
ACCOUNT_TIMEOUT = 15  # seconds
TRANSCRIPTION_TIMEOUT = 90  # OpenRouter's providers give up after 60
ANSWER_LIMIT = 2 * 1024 * 1024
# Media type a browser records -> file extension OpenRouter recognises.
AUDIO_TYPES = {"audio/webm": "webm", "audio/ogg": "ogg", "audio/mp4": "m4a", "audio/x-m4a": "m4a", "audio/aac": "aac",
               "audio/mpeg": "mp3", "audio/wav": "wav", "audio/x-wav": "wav", "audio/wave": "wav", "audio/flac": "flac"}


class _NoRedirect(HTTPRedirectHandler):  # a redirect could take the key to another address
    def redirect_request(self, *_):
        return None


_OPENER = build_opener(_NoRedirect)


@dataclass(frozen=True)
class Answer:
    status: int
    body: object  # parsed JSON, or text when the answer is not JSON

    @property
    def ok(self) -> bool:
        return 200 <= self.status < 300


def send(method, path, *, body=None, data=None, content_type=None, key=None, timeout=ACCOUNT_TIMEOUT) -> Answer:
    """body is sent as JSON, else data as content_type. HTTP error statuses are answers, not exceptions."""
    headers = {"Accept": "application/json", "User-Agent": AGENT, "X-Title": AGENT}
    if key is not None:
        headers["Authorization"] = "Bearer " + key
    if body is not None:
        data, content_type = json.dumps(body, separators=(",", ":")).encode(), "application/json"
    if data is not None:
        headers["Content-Type"] = content_type
    request = Request(BASE + path, data=data, headers=headers, method=method)
    try:
        try:
            response = _OPENER.open(request, timeout=timeout)
        except HTTPError as error:
            response = error
        with response:
            raw, status = response.read(ANSWER_LIMIT + 1), response.status
    except (OSError, ValueError):
        raise DomainError("operation_unavailable", "OpenRouter could not be reached. Try again in a moment.") from None
    parsed = text = raw[:ANSWER_LIMIT].decode("utf-8", "replace")
    if len(raw) <= ANSWER_LIMIT:
        with suppress(ValueError):
            parsed = json.loads(text)
    return Answer(status, parsed)


def multipart(fields, *, file_name, file_type, file_bytes, boundary=None):
    """(content_type, body) of a form upload whose file part is named "file"."""
    boundary = boundary or "qorqbot-" + uuid.uuid4().hex
    part = f"--{boundary}\r\nContent-Disposition: form-data; name="
    head = "".join(f'{part}"{name}"\r\n\r\n{value}\r\n' for name, value in fields.items())
    head += f'{part}"file"; filename="{file_name}"\r\nContent-Type: {file_type}\r\n\r\n'
    body = b"".join((head.encode(), file_bytes, f"\r\n--{boundary}--\r\n".encode()))
    return "multipart/form-data; boundary=" + boundary, body


def _member(answer, name):
    return answer.body.get(name) if answer.ok and isinstance(answer.body, dict) else None


def _number(value):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


class OpenRouterClient:
    def __init__(self, send=send):
        self.send = send

    def exchange(self, code, verifier) -> str:
        """Trades a sign-in code for the owner's key."""
        answer = self.send("POST", "/api/v1/auth/keys",
                           body={"code": code, "code_verifier": verifier, "code_challenge_method": "S256"})
        key = _member(answer, "key")
        if not isinstance(key, str) or not key:
            raise DomainError("openrouter_key_refused", "OpenRouter did not accept the sign-in. Sign in again.")
        return key

    def key_info(self, key) -> dict:
        answer = self.send("GET", "/api/v1/key", key=key)
        if answer.status in (401, 403):
            raise DomainError("openrouter_key_refused", "OpenRouter did not accept this key")
        data = _member(answer, "data")
        if not isinstance(data, dict):
            raise DomainError("operation_unavailable",
                              "OpenRouter did not answer about the key. Try again in a moment.")
        return {"limit_usd": _number(data.get("limit")), "remaining_usd": _number(data.get("limit_remaining")),
                "used_usd": _number(data.get("usage")), "free_tier": data.get("is_free_tier") is True}

    def transcribe(self, key, audio, *, media_type, model, language=None, provider=None) -> dict:
        """{"text", "cost_usd", "seconds"}; provider is only tried first."""
        fields = {"model": model}
        if language:
            fields["language"] = language
        if provider:
            fields["provider"] = json.dumps({"order": [provider]}, separators=(",", ":"))
        content_type, data = multipart(fields, file_name="recording." + AUDIO_TYPES[media_type], file_type=media_type,
                                       file_bytes=audio)
        answer = self.send("POST", "/api/v1/audio/transcriptions", data=data, content_type=content_type, key=key,
                           timeout=TRANSCRIPTION_TIMEOUT)
        if answer.status in (401, 403):
            raise DomainError("operation_unavailable", "OpenRouter did not accept the saved key. Connect OpenRouter "
                                                       "again in Settings, Connections.")
        if answer.status == 402:
            raise DomainError("operation_unavailable", "Your OpenRouter balance is too low for voice input. Add credits "
                                                       "at openrouter.ai.")
        text = _member(answer, "text")
        if not isinstance(text, str):
            error = answer.body.get("error") if isinstance(answer.body, dict) else None
            reason = error.get("message") if isinstance(error, dict) else error
            detail = (f": {' '.join(reason.split())[:300]}" if isinstance(reason, str) and reason.strip()
                      else ". Try again in a moment.")
            raise DomainError("operation_unavailable", "OpenRouter could not turn the recording into text" + detail)
        usage = answer.body.get("usage")
        usage = usage if isinstance(usage, dict) else {}
        return {"text": text.strip(), "cost_usd": _number(usage.get("cost")), "seconds": _number(usage.get("seconds"))}
