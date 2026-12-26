import mimetypes
import os

from qorqut.outbound_files.validation import inspect_image, invalid, media_invalid, validate_filename
from qorqut_operations.contracts import DomainError
from .media_schema import MAX_BYTES, SEND_AS
from .store import is_control, utf16_units

CAPTION_LIMIT = 1024  # of characters, and again of UTF-16 units
PHOTO_MIME = {"JPEG": "image/jpeg", "PNG": "image/png"}
PHOTO_SIDES = 10_000  # width plus height, in pixels
PHOTO_RATIO = 20
# A mapping of its own never reads the system's MIME files, so a name has the same type on every computer.
_TYPES = mimetypes.MimeTypes()


def byte_limit(send_as):
    if send_as not in SEND_AS:
        raise invalid("send_as must be document or photo", "send_as")
    return MAX_BYTES[send_as]


def validate_caption(text):
    if not isinstance(text, str):
        raise invalid("caption must be text", "caption")
    problem = None
    if len(text) > CAPTION_LIMIT:
        problem = f"exceeds {CAPTION_LIMIT} characters"
    elif any("\ud800" <= char <= "\udfff" for char in text):
        problem = "must be valid Unicode text"
    elif utf16_units(text) > CAPTION_LIMIT:
        problem = f"exceeds {CAPTION_LIMIT} UTF-16 code units"
    elif any(is_control(char) and char not in "\n\r\t" for char in text):
        problem = "contains a control character; only line feed, carriage return and tab are allowed"
    if problem:
        raise invalid("caption " + problem, "caption")
    return text


def document_mime(filename):
    return _TYPES.guess_type(filename, strict=True)[0] or "application/octet-stream"


def _photo_bounds(image):
    """Runs on the header alone, before any pixel is decoded."""
    short, long = sorted(image.size)
    if short < 1:
        raise media_invalid("The image dimensions must be positive", "dimensions")
    if short + long > PHOTO_SIDES:
        raise media_invalid(f"The image width plus height exceeds {PHOTO_SIDES} pixels", "dimensions")
    if long > PHOTO_RATIO * short:
        raise media_invalid(f"The image is more than {PHOTO_RATIO} times longer than it is wide", "aspect_ratio")
    if getattr(image, "is_animated", False) or getattr(image, "n_frames", 1) > 1:
        raise media_invalid("An animated or multi-frame image cannot be sent as a photo", "frames")


def validate_snapshot(stream, *, send_as, size, filename):
    """The metadata of a sealed snapshot; a photo's also has format, width and height. ``stream`` is left rewound."""
    limit, name = byte_limit(send_as), validate_filename(filename)
    if type(size) is not int:
        raise invalid("size must be an integer byte count", "size")
    if size < 1:
        raise DomainError("file_empty", "The file is empty", details={"field": "size"})
    if size > limit:
        raise DomainError("file_too_large", f"The file exceeds the {limit:,}-byte limit for a {send_as}",
                          details={"field": "size", "limit": limit})
    if not (hasattr(stream, "seekable") and stream.seekable()):
        raise ValueError("A snapshot stream must be seekable")
    try:
        if stream.seek(0, os.SEEK_END) != size:
            raise invalid("The snapshot holds a different number of bytes than its declared size", "size")
        stream.seek(0)
        found = ({"mime": document_mime(name)} if send_as == "document"
                 else inspect_image(stream, formats=PHOTO_MIME, check=_photo_bounds))
        return {"send_as": send_as, "filename": name, "size": size, **found}
    finally:
        stream.seek(0)
