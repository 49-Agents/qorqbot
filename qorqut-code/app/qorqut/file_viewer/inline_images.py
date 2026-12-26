"""Relative images of a preview, embedded as data URIs; other markup is left as written."""
from __future__ import annotations

import base64
import html as htmllib
from html.parser import HTMLParser
from itertools import accumulate
import posixpath
from urllib.parse import unquote, urlsplit

from qorqut_operations.contracts import DomainError

from . import previews
from .paths import normalize_path

MAX_IMAGES = 32
IMAGE_BYTES = 2 * 1024 * 1024
TOTAL_BYTES = 8 * 1024 * 1024


def image_mime(name, data):
    if mime := previews.image_mime(data):
        return mime
    if data[4:8] == b"ftyp" and data[8:12] in (b"avif", b"avis"):
        return "image/avif"
    if previews.extension(name) == "svg":
        text = previews.decode(data, truncated=False)
        if text is not None and "<svg" in text[:4096].lower():
            return "image/svg+xml"
    return None


class _Tags(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=False)
        self.found = []

    def _tag(self, tag, attrs, closed):
        # A browser uses the first src attribute.
        source = next((value for name, value in attrs if name == "src"), None)
        if tag == "img" and source is not None:
            self.found.append((*self.getpos(), self.get_starttag_text(), source, attrs, closed))

    def handle_starttag(self, tag, attrs):
        self._tag(tag, attrs, False)

    def handle_startendtag(self, tag, attrs):
        self._tag(tag, attrs, True)


def _images(text):
    """(start or None when the tag cannot be located, end, src, attrs, self-closing) of each <img src>."""
    parser = _Tags()
    parser.feed(text)
    parser.close()
    offsets = [0, *accumulate(len(line) + 1 for line in text.split("\n"))]
    for line, column, raw, source, attrs, closed in parser.found:
        start = offsets[line - 1] + column
        end = start + len(raw)
        yield start if text[start:end] == raw else None, end, source, attrs, closed


def _splice(text, edits):
    for start, end, replacement in reversed(edits):
        text = text[:start] + replacement + text[end:]
    return text


def images_as_text(text):
    """Every <img> without a data:image/ src becomes its escaped alt text."""
    edits = [(start, end, htmllib.escape(next((value for name, value in attrs if name == "alt"), None) or ""))
             for start, end, source, attrs, _ in _images(text)
             if start is not None and not source.strip().startswith("data:image/")]
    return _splice(text, edits)


def _local_path(value, base_dir):
    """None for anything but a relative reference; raises for a path the viewer refuses."""
    value = value.strip()
    if not value or value.startswith(("/", "#")):
        return None
    parts = urlsplit(value)
    if parts.scheme or parts.netloc or not parts.path:
        return None
    return normalize_path(posixpath.normpath(posixpath.join(base_dir, unquote(parts.path))), ())


def inline_images(text, base_dir, open_file):
    """(html, counts). ``open_file(path)`` opens a root-relative file; None reads no file."""
    loaded, total, edits = {}, 0, []
    counts = {"inlined": 0, "unavailable": 0}

    def embed(path):
        nonlocal total
        if path in loaded:
            return loaded[path]
        loaded[path] = None
        if open_file is None or len(loaded) > MAX_IMAGES:
            return None
        try:
            opened = open_file(path)
        except (DomainError, OSError, ValueError):
            return None
        try:
            if opened.size > IMAGE_BYTES or total + opened.size > TOTAL_BYTES:
                return None
            data, cut = opened.read_preview(IMAGE_BYTES)
        except OSError:
            return None
        finally:
            opened.close()
        mime = None if cut else image_mime(opened.name, data)
        if mime is None or total + len(data) > TOTAL_BYTES:
            return None
        total += len(data)
        loaded[path] = f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}"
        return loaded[path]

    for start, end, source, attrs, closed in _images(text):
        try:
            path = _local_path(source, base_dir)
        except (DomainError, ValueError):
            counts["unavailable"] += 1
            continue
        if path is None:
            continue
        uri = embed(path)
        if uri is None or start is None:
            counts["unavailable"] += 1
            continue
        counts["inlined"] += 1
        values = list(attrs)
        values[next(index for index, (name, _) in enumerate(attrs) if name == "src")] = ("src", uri)
        body = "".join(f" {name}" if value is None else f' {name}="{htmllib.escape(value)}"' for name, value in values)
        edits.append((start, end, f"<img{body}{' /' if closed else ''}>"))
    return _splice(text, edits), counts
