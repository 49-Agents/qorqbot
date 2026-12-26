from __future__ import annotations

import base64
import io
import mimetypes

from qorqut.outbound_files.validation import inspect_image, invalid, media_invalid
from qorqut_operations.contracts import DomainError

MiB = 1024 * 1024
LIMITS = {"image": 16 * MiB, "video": 64 * MiB, "audio": 16 * MiB, "voice": 16 * MiB, "document": 100 * MiB}
KINDS = tuple(LIMITS)
CAPTION_MAX = 1024
IMAGE_MIME = {"JPEG": "image/jpeg", "PNG": "image/png", "WEBP": "image/webp"}
THUMBNAIL_SIDE = 320
THUMBNAIL_MAX_BYTES = 64 * 1024
_MIME_TYPES = mimetypes.MimeTypes()  # ignores the system's MIME files


def mime_for(filename):
    guessed = _MIME_TYPES.guess_type(filename, strict=True)[0] if isinstance(filename, str) else None
    return guessed or "application/octet-stream"


def validate_caption(text):
    if not isinstance(text, str):
        raise invalid("caption must be text", "caption")
    if len(text) > CAPTION_MAX:
        raise invalid(f"caption exceeds {CAPTION_MAX} characters", "caption")
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        raise invalid("caption must be valid Unicode text", "caption") from None
    if "\0" in text:
        raise invalid("caption cannot contain a NUL character", "caption")
    return text


def _ogg_opus(stream):
    stream.seek(0)
    header = stream.read(4096)
    if len(header) < 28 or header[:4] != b"OggS":
        return False
    return header[27 + header[26]:].startswith(b"OpusHead")


def file_kind_check(kind, mime, opened_stream):
    """The MIME type to send; `opened_stream` must be seekable."""
    if kind not in LIMITS:
        raise invalid(f"send_as must be one of {', '.join(KINDS)}", "send_as")
    if kind == "image":
        return inspect_image(opened_stream, formats=IMAGE_MIME)["mime"]
    if kind == "voice":
        if not _ogg_opus(opened_stream):
            raise media_invalid("A voice note must be an OGG/Opus file; send it as audio instead")
        return "audio/ogg; codecs=opus"
    return mime


def thumbnail(data):
    try:
        from PIL import Image
    except ImportError as exc:
        raise DomainError("operation_unavailable", "Image validation is not available in this installation") from exc
    try:
        with Image.open(io.BytesIO(data)) as source:
            source.thumbnail((THUMBNAIL_SIDE, THUMBNAIL_SIDE))
            with source.convert("RGB") as image:
                for quality in (70, 60, 50, 40, 30):
                    buffer = io.BytesIO()
                    image.save(buffer, "JPEG", quality=quality)
                    if buffer.tell() <= THUMBNAIL_MAX_BYTES:
                        break
    except Exception as exc:  # Pillow raises many types for bad input.
        raise media_invalid("The file is not a valid JPEG, PNG or WebP image", type(exc).__name__) from None
    return "data:image/jpeg;base64," + base64.b64encode(buffer.getvalue()).decode("ascii")
