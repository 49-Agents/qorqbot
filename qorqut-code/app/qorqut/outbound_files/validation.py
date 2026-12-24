"""File name, digest and image checks shared by the outbound file operations.

Pure checks on values and bytes; nothing here opens a path, reads the database or contacts a provider. Every failure is a
``DomainError`` raised before any delivery is queued, so a caller can classify it as a pre-send refusal:

``validation_error``  a file name or digest the contract does not accept (``details.field`` names it)
``media_invalid``     the bytes are not an image of one of the accepted formats (corrupt, another format, an animation or
                      a bound the caller set)
``operation_unavailable``  Pillow is not installed in this environment

Image bytes are verified (container integrity) and decoded only to be checked; they are never re-encoded, resized or
modified. Pillow is imported lazily so that importing this module never requires it.
"""

from __future__ import annotations

import unicodedata

from qorqut_operations.contracts import DomainError

FILENAME_MAX_BYTES = 255

# Explicit embedding, override and isolate controls: invisible, and able to disguise an extension in a displayed name. The
# multipart file name contract does not refuse them; workspace source paths do (``sources.normalize_workspace_path``).
BIDI_CONTROLS = frozenset("‪‫‬‭‮⁦⁧⁨⁩")


def invalid(message, field=None, *, code="validation_error"):
    return DomainError(code, message, details={"field": field} if field else None)


def media_invalid(message, reason=None):
    return DomainError("media_invalid", message, details={"reason": reason} if reason else None)


def validate_filename(name):
    """The file name unchanged when it is valid for the multipart upload, otherwise ``validation_error``.

    This is exactly the transport's header-safe contract: valid Unicode (a lone surrogate, Unicode category Cs, is refused),
    1 to 255 UTF-8 bytes, not ``.`` or ``..``, and none of a forward slash, a backslash, an ASCII double quote or a character
    of category Cc (control), Zl (line separator) or Zp (paragraph separator). A double quote is refused rather than escaped
    or renamed, so the name queued is the name uploaded. Everything else is preserved exactly and never normalized. Workspace
    source paths apply stronger rules of their own before this check."""
    if not isinstance(name, str) or not name:
        raise invalid("A file name is required", "filename")
    try:
        encoded = name.encode("utf-8")
    except UnicodeEncodeError:
        raise invalid("The file name must be valid Unicode text", "filename") from None
    if len(encoded) > FILENAME_MAX_BYTES:
        raise invalid(f"The file name exceeds {FILENAME_MAX_BYTES} UTF-8 bytes", "filename")
    if name in {".", ".."}:
        raise invalid("The file name must be a plain name, not . or ..", "filename")
    for char in name:
        if char in '/\\"' or unicodedata.category(char) in {"Cc", "Zl", "Zp"}:
            raise invalid("The file name contains a separator, quote or control character", "filename")
    return name


def validate_sha256(value, field="expected_sha256"):
    """A lowercase 64-character hexadecimal SHA-256 digest, unchanged."""
    if not isinstance(value, str) or len(value) != 64 or any(char not in "0123456789abcdef" for char in value):
        raise invalid(f"{field} must be exactly 64 lowercase hexadecimal characters", field)
    return value


# ----- images ---------------------------------------------------------------------------------------------------------


class _Borrowed:
    """Lends a caller's stream to Pillow, whose ``Image.close`` would otherwise close the stream it was given."""

    def __init__(self, stream):
        self._stream = stream
        self.read, self.seek, self.tell = stream.read, stream.seek, stream.tell

    def readable(self):
        return True

    def seekable(self):
        return True

    def close(self):
        pass


def _open_checked(Image, stream, formats, check=None):
    """The image opened from the start of ``stream``, after every header-only bound has been checked.

    Only the decoders of the accepted ``formats`` are tried, so another format is never decoded at all. ``check`` (when
    given) applies the caller's own bounds to the opened image and raises its own refusal. Nothing is decoded here, so a
    refusal costs no pixel work. The caller closes the returned image."""
    stream.seek(0)
    image = Image.open(_Borrowed(stream), formats=tuple(formats))
    try:
        if image.format not in formats:
            # A multi-picture JPEG opens as MPO.
            raise media_invalid(f"The file must be a {_accepted(formats)} image", "format")
        if check is not None:
            check(image)
    except BaseException:
        image.close()
        raise
    return image


def _accepted(formats):
    names = list(formats)
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " or " + names[-1]


def inspect_image(stream, *, formats, check=None):
    """``{"mime", "format", "width", "height"}`` of one image in the accepted ``formats``, or a refusal.

    ``stream`` must be seekable. Container integrity comes first: Pillow's own ``verify`` walks the chunk structure of the
    whole file (a PNG's chunk checksums up to its end marker, truncation) and invalidates the image it is called on. It is
    not a guarantee about every byte: a damaged final IEND checksum, for one, is not noticed. Its reads are bounded by what
    the caller put in the stream. Then a fresh image over the same unmodified bytes, whose ``check`` bounds are applied again,
    is decoded completely. ``formats`` maps each accepted format name to the MIME type sent with it, so the type
    returned is that of the actual image format."""
    try:
        from PIL import Image
    except ImportError as exc:
        raise DomainError("operation_unavailable", "Image validation is not available in this installation") from exc
    image = None
    try:
        checked = _open_checked(Image, stream, formats, check)
        try:
            checked.verify()
        finally:
            checked.close()
        image = _open_checked(Image, stream, formats, check)
        image.load()
        return {"mime": formats[image.format], "format": image.format, "width": image.width, "height": image.height}
    except DomainError:
        raise
    except Exception as exc:  # Pillow reports corrupt, truncated or bomb input through many exception types.
        raise media_invalid(f"The file is not a valid {_accepted(formats)} image", type(exc).__name__) from None
    finally:
        if image is not None:
            image.close()