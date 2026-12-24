"""Limits and file rules for the files the owner sends from his personal WhatsApp.

These limits are the owner's, adjustable here in one place: an image may be 16 MiB, a video 64 MiB, an audio file or a
voice note 16 MiB and any other document 100 MiB. A caption is at most 1024 characters. The connector's own helper does not
repeat these limits: it enforces only WhatsApp's own 2 GiB ceiling, so raising one here needs no helper change.

The file kind decides what is accepted beyond the size: an image has to open with Pillow as a JPEG, PNG or WebP file, and a
voice note has to be an OGG file with the Opus codec (otherwise it is sent as audio). Audio, video and documents are checked
for their size alone. The MIME type sent with a file comes from its name's extension, an image takes the type Pillow itself
detects and a voice note is always ``audio/ogg; codecs=opus``.

A thumbnail for the owner's own review card is made here too: at most 320 pixels on the long side, JPEG, under 64 KB.
"""

from __future__ import annotations

import base64
import io
import mimetypes

from qorqut_operations.contracts import DomainError

from qorqut.outbound_files.validation import inspect_image, invalid, media_invalid

MiB = 1024 * 1024
LIMITS = {"image": 16 * MiB, "video": 64 * MiB, "audio": 16 * MiB, "voice": 16 * MiB, "document": 100 * MiB}
CAPTION_MAX = 1024
KINDS = tuple(LIMITS)
VOICE_MIME = "audio/ogg; codecs=opus"
DEFAULT_MIME = "application/octet-stream"
IMAGE_MIME = {"JPEG": "image/jpeg", "PNG": "image/png", "WEBP": "image/webp"}
THUMBNAIL_SIDE = 320
THUMBNAIL_QUALITY = 70
THUMBNAIL_MAX_BYTES = 64 * 1024
THUMBNAIL_QUALITIES = (THUMBNAIL_QUALITY, 60, 50, 40, 30)
# An Ogg page header is 27 bytes and its segment table follows it; the identification header is its first packet.
_OGG_HEADER = 27
_OGG_READ = 4096
_OPUS_HEAD = b"OpusHead"

# A private mapping that never reads system MIME files, so the same name always gets the same type.
_MIME_TYPES = mimetypes.MimeTypes()


def mime_for(filename):
    """The declared content type of a file: from its name's extension, or ``application/octet-stream``."""
    if not isinstance(filename, str):
        return DEFAULT_MIME
    return _MIME_TYPES.guess_type(filename, strict=True)[0] or DEFAULT_MIME


def validate_caption(text):
    """The caption unchanged when it is plain text of at most 1024 characters with no NUL character; ``""`` means none.

    Nothing is trimmed or normalized, so the text the owner reads is exactly what was accepted."""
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
    """Whether the first Ogg page of ``stream`` carries the Opus identification header."""
    stream.seek(0)
    header = stream.read(_OGG_READ)
    if len(header) < _OGG_HEADER + 1 or header[:4] != b"OggS":
        return False
    start = _OGG_HEADER + header[_OGG_HEADER - 1]
    return header[start:start + len(_OPUS_HEAD)] == _OPUS_HEAD


def file_kind_check(kind, mime, opened_stream):
    """The MIME type to send for one opened file, or a refusal: this is the one place for the type rules.

    ``mime`` is the type the name declared (``mime_for``). An image must open with Pillow as a JPEG, PNG or WebP file and
    takes the type Pillow detects; a voice note must be OGG with the Opus codec and is sent as ``audio/ogg; codecs=opus``;
    audio, video and documents are returned with the declared type unchanged. ``opened_stream`` must be seekable and is
    rewound on return."""
    if kind not in LIMITS:
        raise invalid(f"send_as must be one of {', '.join(KINDS)}", "send_as")
    if kind == "image":
        return inspect_image(opened_stream, formats=IMAGE_MIME)["mime"]
    if kind == "voice":
        if not _ogg_opus(opened_stream):
            raise media_invalid("A voice note must be an OGG/Opus file; send it as audio instead")
        return VOICE_MIME
    return mime


def thumbnail(data):
    """A ``data:image/jpeg;base64,...`` thumbnail of one image, at most 320 pixels on the long side and under 64 KB.

    Made with Pillow from the sealed bytes. The quality starts at 70 and is lowered only when the result would be larger
    than the card should carry."""
    try:
        from PIL import Image
    except ImportError as exc:
        raise DomainError("operation_unavailable", "Image validation is not available in this installation") from exc
    try:
        source = Image.open(io.BytesIO(data))
        try:
            source.thumbnail((THUMBNAIL_SIDE, THUMBNAIL_SIDE))
            image = source.convert("RGB")
        finally:
            source.close()
        try:
            buffer = io.BytesIO()
            for quality in THUMBNAIL_QUALITIES:
                buffer = io.BytesIO()
                image.save(buffer, "JPEG", quality=quality)
                if buffer.tell() <= THUMBNAIL_MAX_BYTES:
                    break
        finally:
            image.close()
    except DomainError:
        raise
    except Exception as exc:  # Pillow reports corrupt or unsupported input through many exception types.
        raise media_invalid("The file is not a valid JPEG, PNG or WebP image", type(exc).__name__) from None
    return "data:image/jpeg;base64," + base64.b64encode(buffer.getvalue()).decode("ascii")