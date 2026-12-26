from __future__ import annotations

import codecs
import csv
import html as htmllib
import io
import posixpath
from urllib.parse import unquote, urlsplit

from markdown_it import MarkdownIt

from .paths import VIEWER_PATH, viewer_url

PREVIEW_BYTES = 2 * 1024 * 1024
SNIFF_BYTES = 8 * 1024
MAX_RENDERED_CHARS = 4 * 1024 * 1024
CSV_MAX_ROWS, CSV_MAX_COLUMNS = 200, 50
CSV_CELL_CHARS, CSV_TOTAL_CHARS = 400, 500_000
MARKDOWN_EXTENSIONS = {"md", "markdown"}
HTML_EXTENSIONS = {"html", "htm"}
FRAME_CSP = ("default-src 'none'; style-src 'unsafe-inline'; img-src data:; font-src data:; "
             "base-uri 'none'; form-action 'none'")
# The target-only base makes links try a new window, which the sandbox refuses: a click does nothing.
FRAME_PREFIX = f'<!doctype html><meta http-equiv="Content-Security-Policy" content="{FRAME_CSP}"><base target="_blank">'

_markdown = MarkdownIt("commonmark", {"html": False, "linkify": False, "typographer": False})
_markdown.enable(["table", "strikethrough"])


def extension(name):
    return name.rsplit(".", 1)[-1].lower() if "." in name.strip(".") else ""


def kind_for(name):
    ext = extension(name)
    if ext in MARKDOWN_EXTENSIONS:
        return "markdown"
    return "csv" if ext == "csv" else "html" if ext in HTML_EXTENSIONS else "text"


def decode(data, *, truncated):
    """UTF-8 text without NUL, or None; a character cut by truncation is allowed."""
    if b"\0" in data:
        return None
    try:
        text = codecs.getincrementaldecoder("utf-8")().decode(data, final=not truncated)
    except UnicodeDecodeError:
        return None
    return text.removeprefix("\ufeff")


def image_mime(data):
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def is_pdf(data):
    return b"%PDF-" in data[:1024]


def video_mime(data):
    if data[4:8] == b"ftyp":
        return "video/mp4"
    return "video/webm" if data.startswith(b"\x1a\x45\xdf\xa3") else None


def sniff(name, data):
    if image_mime(data):
        return "image"
    if is_pdf(data):
        return "pdf"
    if video_mime(data):
        return "video"
    return "binary" if decode(data[:SNIFF_BYTES], truncated=True) is None else kind_for(name)


def link_target(href, base_dir):
    """None turns the link into plain text."""
    parts = urlsplit(href)
    scheme = parts.scheme.lower()
    if scheme == "mailto" or scheme in ("http", "https") and parts.netloc:
        return href
    if parts.scheme or parts.netloc or not parts.path:
        return None
    if parts.path == VIEWER_PATH and parts.query:
        return f"{VIEWER_PATH}?{parts.query}"
    if base_dir is None or parts.path.startswith("/"):
        return None
    joined = posixpath.normpath(posixpath.join(base_dir, unquote(parts.path)))
    return None if joined.startswith(("..", "/")) or joined == "." else viewer_url(path=joined)


def render_markdown(text, base_dir=None):
    lines, front = text.split("\n"), None
    if lines[0].rstrip() == "---":
        end = next((index for index in range(1, min(len(lines), 200)) if lines[index].rstrip() == "---"), None)
        if end:
            front, text = "\n".join(lines[1:end]), "\n".join(lines[end + 1:])
    tokens = _markdown.parse(text)
    for token in tokens:
        if token.type != "inline" or not token.children:
            continue
        blocked = False
        for child in token.children:
            if child.type == "link_open":
                target = link_target(child.attrGet("href") or "", base_dir)
                if target is None:
                    child.tag, child.attrs, blocked = "span", {}, True
                else:
                    child.attrs = {"href": target, "target": "_blank", "rel": "noopener noreferrer"}
            elif child.type == "link_close" and blocked:
                child.tag, blocked = "span", False
    rendered = _markdown.renderer.render(tokens, _markdown.options, {})
    if front is None:
        return rendered
    return (f'<details class="frontmatter"><summary>Properties</summary><pre>{htmllib.escape(front)}</pre></details>\n'
            f"{rendered}")


def csv_preview(text):
    """None when the text is not parseable CSV."""
    rows, budget, more, columns_cut, cells_cut = [], CSV_TOTAL_CHARS, False, False, False
    try:
        for row in csv.reader(io.StringIO(text, newline="")):
            if not row:
                continue
            if len(rows) >= CSV_MAX_ROWS:
                more = True
                break
            columns_cut |= len(row) > CSV_MAX_COLUMNS
            row = row[:CSV_MAX_COLUMNS]
            cells_cut |= any(len(cell) > CSV_CELL_CHARS for cell in row)
            cells = [cell[:CSV_CELL_CHARS] + "\u2026" if len(cell) > CSV_CELL_CHARS else cell for cell in row]
            budget -= sum(map(len, cells))
            if budget < 0:
                more = True
                break
            rows.append(cells)
    except csv.Error:
        return None
    return {"rows": rows, "columns": max(map(len, rows), default=0), "rows_truncated": more,
            "columns_truncated": columns_cut, "cells_truncated": cells_cut}


def build_preview(name, data, *, truncated, size, base_dir=None, embed_images=None):
    """``embed_images(html)`` returns the page with local images embedded, and counts."""
    if image_mime(data):
        return {"kind": "image", "size": size}
    if video_mime(data):
        return {"kind": "video", "size": size}
    common = {"size": size, "preview_bytes": len(data), "truncated": truncated}
    text = decode(data, truncated=truncated)
    if text is None:
        return {"kind": "binary", **common}
    kind = kind_for(name)
    if kind == "csv":
        table = csv_preview(text)
        if table is not None:
            return {"kind": "csv", "text": text, **common, **table}
        return {"kind": "text", "text": text, "csv_unparseable": True, **common}
    payload = {"kind": kind, "text": text, **common}
    embed = None if truncated else embed_images
    if kind == "markdown":
        from .inline_images import images_as_text
        rendered = render_markdown(text, base_dir)
        if len(rendered) > MAX_RENDERED_CHARS:
            return {"kind": "markdown", "text": text, "html": None, **common}
        if embed:
            payload["html"], payload["images"] = embed(rendered)
        else:
            payload["html"] = rendered
        # No frame blocks requests here, so an image that was not embedded keeps only its alt text.
        payload["html"] = images_as_text(payload["html"])
    elif kind == "html":
        payload = {"kind": "html", "text": text, "frame_prefix": FRAME_PREFIX, **common}
        if embed:
            payload["rendered"], payload["images"] = embed(text)
    return payload
