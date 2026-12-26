from __future__ import annotations

import base64
import hashlib
import json
import math
import os
import re
import threading
import uuid
from collections import OrderedDict
from datetime import UTC, datetime
from typing import Any, Callable

import yaml

from .errors import AgenticError, InvalidRequestError

_NAME = "[a-z0-9][a-z0-9._-]{0,63}"
ID_PATTERN = f"^{_NAME}$"
REF_PATTERN = f"^{_NAME}/{_NAME}$"
OPERATION_ID_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._:@-]{0,127}$"

Clock = Callable[[], datetime]


def ensure(ok: Any, message: str, error: type[AgenticError] = InvalidRequestError, *, code: str | None = None,
           **details: Any) -> None:
    if not ok:
        raise error(message, code=code, details=details)


def matches(pattern: str, value: Any) -> bool:
    return isinstance(value, str) and re.match(pattern, value) is not None


def is_id(value: Any) -> bool:
    return matches(ID_PATTERN, value)


def is_ref(value: Any) -> bool:
    return matches(REF_PATTERN, value)


def is_int(value: Any, low: int, high: float = math.inf) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and low <= value <= high


def is_text(value: Any, limit: int) -> bool:
    return isinstance(value, str) and 1 <= len(value) <= limit


def check_operation_id(value: Any, field: str = "operation_id") -> str:
    ensure(matches(OPERATION_ID_PATTERN, value), f"{field} must match {OPERATION_ID_PATTERN}", field=field)
    return value


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def text_or_base64(data: bytes) -> tuple[str, str]:
    try:
        return data.decode("utf-8"), "utf-8"
    except UnicodeDecodeError:
        return base64.b64encode(data).decode("ascii"), "base64"


def dumps(value: Any, **options: Any) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, **options)


def loads(text: str | None) -> Any:
    return None if text is None else json.loads(text)


def unpack(row: Any, *packed: str, names: tuple[str, ...] = ()) -> dict[str, Any]:
    """A database row as a dict, with its JSON columns ``packed`` decoded. ``names`` picks and orders its columns."""
    return {name: loads(row[name]) if name in packed else row[name] for name in names or row.keys()}


def canonical_json(value: Any) -> str:
    return dumps(value, sort_keys=True, separators=(",", ":"))


def json_digest(value: Any) -> str:
    return sha256_hex(canonical_json(value).encode("utf-8"))


def utc_now() -> datetime:
    return datetime.now(UTC)


def iso(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex}"


def load_cache_enabled() -> bool:
    return os.environ.get("QORQUT_DISABLE_LOAD_CACHE") != "1"


def remember(space: dict[str, Any], name: str, limit: int, key: Any, value: Any = None) -> Any:
    """Read, or with ``value`` fill, the LRU cache ``space[name]`` of a module's globals.

    A forked child starts over with a new lock, since a thread that is gone may hold the inherited one."""
    if space[name + "_PID"] != os.getpid():
        space.update({name: OrderedDict(), name + "_LOCK": threading.Lock(), name + "_PID": os.getpid()})
    with space[name + "_LOCK"]:
        cache = space[name]
        if value is not None:
            cache[key] = value
        if key in cache:
            cache.move_to_end(key)
        while len(cache) > limit:
            cache.popitem(last=False)
        return cache.get(key)


_SafeLoader = getattr(yaml, "CSafeLoader", yaml.SafeLoader)


class _StrictLoader(_SafeLoader):
    # Dates and times stay strings.
    yaml_implicit_resolvers = {
        first: [(tag, pattern) for tag, pattern in found if tag != "tag:yaml.org,2002:timestamp"]
        for first, found in _SafeLoader.yaml_implicit_resolvers.items()}


def _unique_mapping(loader, node, deep=False):
    loader.flatten_mapping(node)
    result: dict[Any, Any] = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        try:
            problem = f"found duplicate key {key!r}" if key in result else None
        except TypeError:
            problem = "found an unhashable key"
        if problem:
            raise yaml.constructor.ConstructorError("while constructing a mapping", node.start_mark, problem,
                                                    key_node.start_mark)
        result[key] = loader.construct_object(value_node, deep=deep)
    return result


_StrictLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _unique_mapping)


def _check_json(value, where="$"):
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                raise ValueError(f"{where}: mapping keys must be strings, found {key!r}")
            _check_json(item, f"{where}.{key}")
    elif isinstance(value, list):
        for index, item in enumerate(value):
            _check_json(item, f"{where}[{index}]")
    elif isinstance(value, float) and not math.isfinite(value):
        raise ValueError(f"{where}: non-finite numbers are not valid JSON")
    elif value is not None and not isinstance(value, (str, int, float)):
        raise ValueError(f"{where}: unsupported YAML value of type {type(value).__name__}")


def load_yaml(text: str) -> Any:
    try:
        value = yaml.load(text, Loader=_StrictLoader)
    except yaml.YAMLError as exc:
        raise ValueError(f"invalid YAML: {exc}") from exc
    _check_json(value)
    return value


def dump_yaml(value: Any) -> str:
    return yaml.safe_dump(value, sort_keys=False, allow_unicode=True, default_flow_style=False, width=100)


def split_frontmatter(text: str) -> tuple[dict[str, Any] | None, str | None]:
    """``(frontmatter, error)``; both are ``None`` for a text without a frontmatter block."""
    if not text.startswith(("---\n", "---\r\n")):
        return None, None
    lines = text.splitlines()
    end = next((at for at, line in enumerate(lines) if at and line.rstrip() in ("---", "...")), None)
    if end is None:
        return None, "frontmatter block is not closed"
    try:
        data = load_yaml("\n".join(lines[1:end]))
    except ValueError as exc:
        return None, str(exc)
    if data is None:
        return {}, None
    return (data, None) if isinstance(data, dict) else (None, "frontmatter must be a mapping")
