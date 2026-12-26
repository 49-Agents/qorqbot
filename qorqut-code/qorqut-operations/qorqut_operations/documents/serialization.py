from __future__ import annotations

from functools import lru_cache
import re

import yaml

from qorqut_operations.contracts import plain
from qorqut_operations.errors import DomainError, require
from qorqut_operations.storage.structured import parse_yaml

SLUG = {"type": "string", "pattern": "^[a-z][a-z0-9-]{0,63}$"}
BODY = {"type": "string", "maxLength": 200000}
HASH = {"type": "string", "pattern": "^(sha256:)?[a-f0-9]{64}$"}
MAX_TEXT_BYTES = 2_000_000
CACHED_HEADER_BYTES = 32768
BINARY_KINDS = {"asset", "data_upload"}


def _header(text):
    metadata = parse_yaml(text) or {}
    require(isinstance(metadata, dict), "Document frontmatter must be a mapping", "invalid_document")
    return metadata


# Callers get a copy of the mapping, never the cached one.
_cached_header = lru_cache(maxsize=256)(_header)


def split_document(data):
    """The frontmatter and the body, which keeps its leading blank lines but for the one that ends the framing."""
    try:
        text = data.decode()
    except UnicodeDecodeError as exc:
        raise DomainError("invalid_document", "Document is not UTF-8 text") from exc
    lines = text.splitlines(keepends=True)
    if not lines or lines[0].strip() != "---":
        return {}, text
    end = next((number for number, line in enumerate(lines) if number and line.strip() == "---"), None)
    require(end is not None, "Document frontmatter is unterminated", "invalid_document")
    header = "".join(lines[1:end])
    read = _cached_header if len(header.encode()) <= CACHED_HEADER_BYTES else _header
    return plain(read(header)), re.sub(r"\A\r?\n", "", "".join(lines[end + 1:]))


def document_bytes(metadata, body, *, frontmatter=True):
    require(isinstance(body, str) and len(body.encode()) <= MAX_TEXT_BYTES, "Document exceeds the text size limit")
    if frontmatter:
        header = yaml.safe_dump(plain(metadata), allow_unicode=True, sort_keys=False).rstrip()
        body = f"---\n{header}\n---\n\n{body}"
    return body.encode()


def slugify(title):
    slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:64].rstrip("-")
    return slug if slug[:1].isalpha() else "note-" + (slug[:59] or "untitled")
