from __future__ import annotations

import contextlib
import re
import unicodedata

from qorqut_operations.contracts import DomainError

FILENAME_MAX_BYTES = 255
# Invisible controls that can disguise an extension; refused in workspace paths only, not in upload names.
BIDI_CONTROLS = frozenset("\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069")


def invalid(message, field=None, *, code="validation_error"):
    return DomainError(code, message, details={"field": field} if field else None)


def media_invalid(message, reason=None):
    return DomainError("media_invalid", message, details={"reason": reason} if reason else None)


def validate_filename(name):
    if not isinstance(name, str) or not name:
        raise invalid("A file name is required", "filename")
    try:
        size = len(name.encode("utf-8"))
    except UnicodeEncodeError:
        raise invalid("The file name must be valid Unicode text", "filename") from None
    if size > FILENAME_MAX_BYTES:
        problem = f"The file name exceeds {FILENAME_MAX_BYTES} UTF-8 bytes"
    elif name in {".", ".."}:
        problem = "The file name must be a plain name, not . or .."
    elif any(char in '/\\"' or unicodedata.category(char) in {"Cc", "Zl", "Zp"} for char in name):
        problem = "The file name contains a separator, quote or control character"
    else:
        return name
    raise invalid(problem, "filename")


def validate_sha256(value, field="expected_sha256"):
    if not isinstance(value, str) or not re.fullmatch("[0-9a-f]{64}", value):
        raise invalid(f"{field} must be exactly 64 lowercase hexadecimal characters", field)
    return value


class _Borrowed:
    def __init__(self, stream):
        self.read, self.seek, self.tell = stream.read, stream.seek, stream.tell

    readable = seekable = lambda self: True

    def close(self):
        pass


def inspect_image(stream, *, formats, check=None):
    """``{"mime", "format", "width", "height"}``. ``stream`` is seekable, ``formats`` maps accepted Pillow format
    names to MIME types, and ``check(image)`` applies the caller's bounds before any pixel is decoded."""
    try:
        from PIL import Image
    except ImportError as exc:
        raise DomainError("operation_unavailable", "Image validation is not available in this installation") from exc
    *others, last = formats
    accepted = f"{', '.join(others)} or {last}" if others else last
    try:
        # ``verify`` leaves its image unusable, so the full decode opens the stream again.
        for decode in (False, True):
            stream.seek(0)
            with contextlib.closing(Image.open(_Borrowed(stream), formats=tuple(formats))) as image:
                if image.format not in formats:  # a multi-picture JPEG opens as MPO
                    raise media_invalid(f"The file must be a {accepted} image", "format")
                if check is not None:
                    check(image)
                if decode:
                    image.load()
                    return {"mime": formats[image.format], "format": image.format,
                            "width": image.width, "height": image.height}
                image.verify()
    except DomainError:
        raise
    except Exception as exc:
        raise media_invalid(f"The file is not a valid {accepted} image", type(exc).__name__) from None
