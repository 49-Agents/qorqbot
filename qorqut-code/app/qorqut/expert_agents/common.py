from datetime import datetime
import json
import re

from qorqut_operations.contracts import DomainError

CLASS_ID = re.compile(r"[a-z][a-z0-9-]{0,62}")


def invalid(message, **more) -> DomainError:
    return DomainError("validation_error", message, **more)


def words(value):
    return value if isinstance(value, str) and value else None


def instant(value) -> datetime | None:
    try:
        return datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None


def label(row, fields, default) -> str:
    """The first of the row's ``fields`` that says anything."""
    return next(filter(None, (str(row.get(field) or "").strip() for field in fields)), default)


def mapping(value) -> dict:
    return value if isinstance(value, dict) else {}


def parsed(data) -> dict:
    """The JSON object in ``data``, {} when it holds none."""
    return mapping(attempt(None, json.loads, data))


def compact(document) -> bytes:
    """The bytes of index.json, found.json and info.json."""
    return json.dumps(document, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode("utf-8") + b"\n"


def listing(folder, errors=OSError) -> list:
    try:
        return sorted(folder.iterdir(), key=lambda entry: entry.name)
    except errors:
        return []


def attempt(default, call, *args, **options):
    try:
        return call(*args, **options)
    except Exception:  # noqa: BLE001
        return default


def with_name(text: str, name: str) -> str | None:
    """Sets the ``name`` line of the front matter; None when there is no closed front matter."""
    lines = text.splitlines(keepends=True)
    if not lines or lines[0].rstrip("\r\n") != "---":
        return None
    line = "name: " + json.dumps(name, ensure_ascii=False)
    at = None
    for index, found in enumerate(lines[1:], 1):
        if found.rstrip("\r\n") in ("---", "..."):
            if at is None:
                lines.insert(index, line + "\n")
            else:
                # splitlines also cuts at U+2028, U+0085 and a lone CR: such a piece gets no newline
                lines[at] = line + "\n" * lines[at].endswith("\n")
            return "".join(lines)
        if at is None and found.startswith("name:"):
            at = index
    return None
