from __future__ import annotations

import hashlib
import json
from typing import Any

from qorqut_operations.contracts import DomainError, canonical_bytes

from ..queue.queue import require

FORMAT = "qorqut-source-v1"


def source_document(body: Any, metadata: Any) -> str:
    """The frozen source text, whose exact bytes identify an accepted version."""
    require(isinstance(body, str), "A source body must be text")
    require(isinstance(metadata, dict), "Source metadata must be an object")
    try:
        return canonical_bytes({"format": FORMAT, "body": body, "metadata": metadata}).decode()
    except (TypeError, ValueError) as error:
        raise DomainError("validation_error", "The source must be valid UTF-8 text with plain JSON metadata") from error


def fingerprint(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def check_size(text: str, limit: int | None) -> int:
    size = len(text.encode())
    require(limit is None or size <= limit, f"The source is {size} bytes with its metadata envelope, over the Context limit "
            f"of {limit} bytes; split or shorten it before filing", "source_too_large", details={"size": size, "limit": limit})
    return size


def parse(text: str) -> dict:
    try:
        value = json.loads(text)
    except ValueError as error:
        raise DomainError("validation_error", "The stored source is not valid JSON") from error
    require(isinstance(value, dict) and set(value) == {"format", "body", "metadata"} and value["format"] == FORMAT
            and source_document(value["body"], value["metadata"]) == text,
            "The stored source is not a canonical qorqut-source-v1 document")
    return value
