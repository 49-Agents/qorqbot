from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import re
import stat

from qorqut_agentic.behavior import sources as instruction_sources
from qorqut_operations.contracts import DomainError
from qorqut_system import private_files

from .support import ImportFailure, identifier, open_path, read_chunks, relative, unique

MAX_TEXT_BYTES = 262_144
TOKEN = re.compile(r"\{\{([A-Z][A-Z0-9_]*)\}\}")
PARAMETER = re.compile(r"[A-Z][A-Z0-9_]*\Z")
INDEX_PATHS = {"fastmail": "qorqut_fastmail/resources/index.json",
               "host": "app/qorqut/agentic/assets/index.json",
               "paper": "qorqut_paper/agentic-assets/index.json",
               "telegram": "qorqut_telegram/index.json",
               "whatsapp": "qorqut_whatsapp/index.json"}


def _object(pairs):
    return unique(pairs, lambda key: ValueError(f"Duplicate index key: {key}"))


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def parse_index(raw: bytes) -> list[dict]:
    try:
        _require(len(raw) <= MAX_TEXT_BYTES, "Index exceeds its byte limit")
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=_object)
        _require(isinstance(data, dict) and set(data) == {"schema_version", "entries"} and type(data["schema_version"]) is int
                 and data["schema_version"] in (1, 2), "Expected instruction schema_version 1 or 2 and entries")
        entries = data["entries"]
        _require(isinstance(entries, list) and len(entries) <= 512, "Expected a bounded entries list")
        paths, names = set(), set()
        for entry in entries:
            _require(isinstance(entry, dict) and set(entry) == {"id", "path", "parameters", "source_site"},
                     "Each declaration needs id, path, parameters, source_site")
            name, parameters, site = entry["id"], entry["parameters"], entry["source_site"]
            try:
                identifier(name)
            except ImportFailure:
                raise ValueError("Invalid declaration id") from None
            path = relative(entry["path"])
            _require(path.endswith(".md") and path not in paths and name not in names,
                     "Declarations must name distinct Markdown files and IDs")
            _require(isinstance(parameters, list)
                     and all(isinstance(item, str) and PARAMETER.fullmatch(item) for item in parameters)
                     and len(parameters) == len(set(parameters)), "Parameters must be distinct UPPER_NAME strings")
            _require(isinstance(site, str) and site.count(":") == 1, "source_site must be source/path.py:symbol")
            source, symbol = site.split(":")
            _require(relative(source).endswith(".py") and re.fullmatch(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*", symbol),
                     "Invalid source site")
            paths.add(path)
            names.add(name)
        return entries
    except (ValueError, TypeError) as exc:
        raise ImportFailure("invalid_text_index", str(exc)) from exc


def render_text(text: str, parameters, values) -> str:
    required, tokens, rest = set(parameters), set(TOKEN.findall(text)), TOKEN.sub("", text)
    if tokens != required or "{{" in rest or "}}" in rest:
        raise DomainError("invalid_instruction_template", "Instruction tokens must exactly match declared parameters",
                          details={"declared": sorted(required), "tokens": sorted(tokens)})
    if set(values) != required or not all(isinstance(value, str) for value in values.values()):
        raise DomainError("invalid_instruction_parameters", "Supply exactly the declared string parameters",
                          details={"missing": sorted(required - set(values)), "unknown": sorted(set(values) - required)})
    result = TOKEN.sub(lambda match: values[match[1]], text)
    if len(result.encode("utf-8")) > MAX_TEXT_BYTES:
        raise DomainError("instruction_limit", "Rendered instruction exceeds its byte limit")
    return result


def _root(source_id):
    if source_id == "host":
        return Path(__file__).resolve().parents[2]
    if source_id in INDEX_PATHS:
        spec = importlib.util.find_spec("qorqut_" + source_id)
        if spec and spec.submodule_search_locations:
            return Path(next(iter(spec.submodule_search_locations))).parent
    raise DomainError("unknown_instruction_source", f"No installed instruction contract for {source_id}")


def _read_local(source_id, path):
    oversized = DomainError("instruction_limit", "Instruction resource exceeds its byte limit")
    relative(path)
    if instruction_sources.location(source_id, path) is not None:
        body = instruction_sources.seed_bytes(source_id, path)
    else:
        root = _root(source_id)
        if source_id == "host":  # The source tree has app/ above the package; an installed package does not.
            path = path.removeprefix("app/")
        *folders, name = path.split("/")
        with open_path(root, folders) as parent:
            descriptor = private_files.open_read(parent, name, nonblock=True)
            try:
                info = private_files.stat_folder(descriptor)
                if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_TEXT_BYTES:
                    raise DomainError("invalid_instruction_resource", "Instruction resource must be a bounded regular file")
                body = b"".join(read_chunks(descriptor, MAX_TEXT_BYTES, oversized))
            finally:
                os.close(descriptor)
    if len(body) > MAX_TEXT_BYTES:
        raise oversized
    return body


def declaration(source_id, source_path):
    relative(source_path)
    if source_id not in INDEX_PATHS:
        raise DomainError("unknown_instruction_source", f"No instruction index for {source_id}")
    for entry in parse_index(_read_local(source_id, INDEX_PATHS[source_id])):
        if entry["path"] == source_path:
            return entry
    raise DomainError("undeclared_instruction", f"Instruction is absent from the native index: {source_id}:{source_path}")


def read_resource(view, source_id, source_path, *, symbol=None) -> dict:
    relative(source_path)
    if view is None:
        raise DomainError("missing_agentic_view", "Active instruction composition requires an agentic view")
    resource = view.resource(source_id, source_path, **({} if symbol is None else {"symbol": symbol}))
    text = resource.get("content")
    if resource.get("encoding") != "utf-8" or not isinstance(text, str):
        raise DomainError("invalid_instruction_resource", f"Instruction must be UTF-8: {source_id}:{source_path}")
    if len(text.encode("utf-8")) > MAX_TEXT_BYTES:
        raise DomainError("instruction_limit", f"Instruction exceeds its byte limit: {source_path}")
    return resource


def render(view, source_id, source_path, **values) -> str:
    parameters = declaration(source_id, source_path)["parameters"]
    return render_text(read_resource(view, source_id, source_path)["content"], parameters, values)


def bundled(source_id, source_path, **values) -> str:
    """Renders the installed seed; for use where there is no view yet, never as a fallback for one."""
    parameters = declaration(source_id, source_path)["parameters"]
    return render_text(_read_local(source_id, source_path).decode("utf-8"), parameters, values)
