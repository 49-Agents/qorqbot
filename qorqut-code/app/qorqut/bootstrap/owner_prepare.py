"""The owner's preparation of code folders for owner-directed Claude/Codex sessions.

It writes only its own files and entries inside the given roots, detects conflicts across every root before writing, and
never touches global client configuration, hooks or policy. Each root gets its own copies with an absolute helper path,
because configuration may not propagate into nested repositories.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
import json
from pathlib import Path
import platform
import re
import sys
import tomllib

import tomli_w

from qorqut import owner_sessions
from qorqut_operations.contracts import DomainError, utc_now
from qorqut_operations.storage import safe_io
from qorqut_system import programs as _programs

from .client import path_has_symlink, service_url

DIRECTORY = ".qorqut-owner"
CREDENTIAL = DIRECTORY + "/credential"
HEADERS = DIRECTORY + "/headers"
REGISTRATION = DIRECTORY + "/registration.json"
GITIGNORE_ENTRY = DIRECTORY + "/"
SERVER = "qorqut-owner"
ROUTE = "/mcp/owner"
INSTRUCTION_FILES = ("CLAUDE.md", "AGENTS.md")
BLOCK_START = "<!-- qorqut:owner-session:start -->"
BLOCK_END = "<!-- qorqut:owner-session:end -->"
CODEX_CONFIG = ".codex/config.toml"
CODEX_MARKER = "# Managed by qorqut owner-session preparation"
CODEX_END = "# End qorqut owner-session preparation"
CODEX_NEWLINE = "# Original config final newline:"
MODES = {CREDENTIAL: 0o600, HEADERS: 0o700}
VERSION = 1
TOKEN_PATTERN = re.compile(r"^[A-Za-z0-9_-]{32,512}$")
HEADERS_SCRIPT = _programs.headers_launcher()  # POSIX sh: needs no Python in the prepared folder
REQUIRED_TEXT = (
    "You act on behalf of {owner} in this project. Other sessions are independent. "
    "Follow the owner's current request; do not seek autonomous work, start an inbox/work loop, or claim, "
    "announce, hand off or report work on your own. "
    "A specific owner instruction, such as \"create these tasks\" or \"complete this task\", authorizes that "
    "Qorqut operation without a second confirmation; ask only for missing scope or a materially different action. "
    "Tool access alone never authorizes unrelated Qorqut writes. "
    "Post freeform object notes only in the owner/Ordubashy private conversation. "
    "Your first action in every session must be calling `owner_session_bootstrap`; if it fails, "
    "stop and diagnose the bootstrap before doing other work. If it reports missing diagnostics, "
    "disclose them and request the needed context before relying on it.")
OWNER_FALLBACK = "the installation owner"
_BLOCK = """{start}
# Qorqut owner session: {name}

Project: {name} (`{slug}`), UUID `{id}`.
Qorqut service: {endpoint} — MCP server `{server}` at `{url}`.

{required}

- Start by calling the `owner_session_bootstrap` tool for project orientation and context pointers.
- Fetch deeper context on demand with `context_list`, `context_search` and `context_get`; project
  notes are listed with `notes_list` (target_project_id) and read with `notes_get`.
- Project direction belongs to the owner with Ordubashy, who coordinates execution through the permanent
  workers.
- Use `agents_message_recipients`, `agents_message_send` and `agents_messages_list` for direct
  same-project messages; use `tasks_create` and `tasks_assign` for durable work. Direct messages are
  not the same as owner private conversations on objects.
- Tasks: `tasks_create`, `tasks_update`, close with `tasks_complete`, reopen with `tasks_update` to an open
  status. A work group is an ordinary parent Task (`parent_id`); related items link with `relationships_create`.
- Project Settings and credentials are bound to this project. Use `environment_list` for names
  and retrieve only needed values with `environment_get`; never put secrets in bootstrap, tasks or messages.
- Freeform commentary goes through `owner_conversation_send`; task note fields refuse the owner
  with `channel_required`.
- Qorqut writes need the current revision and an idempotency key; retry a lost response with the same key
  and reread after `revision_conflict`.
- Software and design building stays with {builder}; ordinary local coding and design work keeps your
  usual client settings.
{end}"""


def _conflict(message):
    return DomainError("projection_conflict", message)


def _invalid(message):
    return DomainError("validation_error", message)


def _bad_bundle(message):
    return DomainError("invalid_bundle", message)


def owner_label(name) -> str | None:
    """A display name safe for one Markdown line, or None."""
    value = " ".join(str(name).split()) if isinstance(name, str) else ""
    if not value or len(value) > 200 or "<!--" in value or "-->" in value:
        return None
    return value


def required_text(owner_name=None) -> str:
    label = owner_label(owner_name)
    return REQUIRED_TEXT.format(owner=f"{label} (the installation owner)" if label else OWNER_FALLBACK)


@dataclass(frozen=True)
class Projection:
    files: dict  # {root: {relative name: bytes}}, without the credential
    metadata: dict


def _json_bytes(value) -> bytes:
    return (json.dumps(value, indent=2, sort_keys=True, ensure_ascii=True) + "\n").encode()


def _text(path: Path, *, strict=True) -> str | None:
    """UTF-8 content, or None when absent; without ``strict`` also when unusable."""
    if path_has_symlink(path):
        if strict:
            raise _conflict(f"Managed file {path.name} cannot follow a symbolic link")
        return None
    try:
        return safe_io.read_bytes(path).decode()
    except FileNotFoundError:
        return None
    except DomainError:
        if strict:
            raise
    except UnicodeDecodeError as exc:
        if strict:
            raise _conflict(f"Existing {path.name} is not UTF-8 text") from exc
    return None


def _require_directory(path: Path, kind: str) -> None:
    if not path.is_absolute() or ".." in path.parts:
        raise _invalid(f"The {kind} must be an absolute path without parent components")
    if path_has_symlink(path):
        raise _conflict(f"The {kind} must not contain a symbolic link")
    if not path.is_dir():
        raise _invalid(f"The {kind} must be an existing local directory")


def resolve_roots(code_root, nested=(), outside_roots=()) -> list[Path]:
    """The explicit roots, top code root first."""
    top = Path(code_root)
    _require_directory(top, "code root")
    roots = [top]
    for entry in nested:
        relative = Path(entry)
        if relative.is_absolute() or ".." in relative.parts or not str(entry).strip():
            raise _invalid("A nested root must be a relative path inside the code root")
        _require_directory(top / relative, "nested root")
        roots.append(top / relative)
    for path in map(Path, outside_roots):
        _require_directory(path, "prepared root")
        roots.append(path)
    if len(set(roots)) != len(roots):
        raise _invalid("Each prepared root must be given once")
    return roots


def resolve_project(database, project) -> dict:
    """By UUID or slug; the UUID wins."""
    value = str(project or "").strip()
    if not value:
        raise _invalid("A project UUID or slug is required")
    with database.read() as uow:
        rows = uow.connection.execute(
            "SELECT id, slug, name, archived_at FROM projects WHERE id=? OR slug=?", (value, value)).fetchall()
    row = next((row for row in rows if row["id"] == value), rows[0] if rows else None)
    if row is None:
        raise DomainError("not_found", "No project matches this identifier")
    return {key: row[key] for key in ("id", "slug", "name")}


def resolve_owner_name(database) -> str | None:
    with database.read() as uow:
        row = uow.connection.execute(
            "SELECT p.display_name FROM installation i JOIN principals p ON p.id=i.owner_principal_id "
            "WHERE i.id='service' AND p.kind='human'").fetchone()
    return owner_label(row["display_name"]) if row else None


def instruction_block(project: dict, endpoint: str, owner_name=None) -> str:
    return _BLOCK.format(
        start=BLOCK_START, end=BLOCK_END, name=project["name"], slug=project["slug"], id=project["id"],
        endpoint=endpoint, server=SERVER, url=endpoint + ROUTE, required=required_text(owner_name),
        builder=owner_label(owner_name) or OWNER_FALLBACK)


def _instruction_file(path: Path, block: str) -> bytes:
    text = _text(path)
    if text is None or not text.strip():
        return (block + "\n").encode()
    start, end = text.find(BLOCK_START), text.find(BLOCK_END)
    if (text.count(BLOCK_START) > 1 or text.count(BLOCK_END) > 1
            or (start < 0) != (end < 0) or (start >= 0 and end < start)):
        raise _conflict(f"Existing {path.name} has an unbalanced owner-session block and needs reconciliation")
    if start >= 0:
        return (text[:start] + block + text[end + len(BLOCK_END):]).encode()
    return (text.rstrip("\n") + "\n\n" + block + "\n").encode()


def _mcp_file(path: Path, endpoint: str, helper: str) -> bytes:
    text = _text(path)
    document = {}
    if text is not None and text.strip():
        try:
            document = json.loads(text)
        except ValueError as exc:
            raise _conflict("Existing .mcp.json is not valid JSON and needs reconciliation") from exc
        if not isinstance(document, dict):
            raise _conflict("Existing .mcp.json must be a JSON object")
    servers = document.get("mcpServers", {})
    if not isinstance(servers, dict):
        raise _conflict("Existing .mcp.json has an unusable mcpServers value")
    existing = servers.get(SERVER)
    # JSON has no markers: the helper path is what shows the entry is ours.
    if existing is not None and (not isinstance(existing, dict) or existing.get("type") != "http"
                                 or existing.get("headersHelper") != helper):
        raise _conflict(f"Existing .mcp.json already owns the {SERVER} server name")
    entry = {"type": "http", "url": endpoint + ROUTE, "headersHelper": helper}
    return _json_bytes({**document, "mcpServers": {**servers, SERVER: entry}})


def _gitignore_file(path: Path) -> bytes | None:
    """None when the entry is there."""
    text = _text(path)
    if text is not None and GITIGNORE_ENTRY in text.splitlines():
        return None
    previous = (text or "").rstrip("\n")
    return ((previous + "\n" if previous.strip() else "") + GITIGNORE_ENTRY + "\n").encode()


def _managed_directory_conflict(root: Path, project: dict) -> None:
    directory = root / DIRECTORY
    if not directory.exists():
        return
    if path_has_symlink(directory) or not directory.is_dir():
        raise _conflict("The owner-session directory is not a managed directory")
    if not any((root / name).exists() for name in (CREDENTIAL, HEADERS, REGISTRATION)):
        return
    text = _text(root / REGISTRATION)
    try:
        value = json.loads(text) if text is not None else None
    except ValueError as exc:
        raise _conflict("Existing .qorqut-owner registration is not valid JSON") from exc
    if not isinstance(value, dict) or value.get("version") != VERSION or value.get("project_id") != project["id"]:
        raise _conflict("Existing .qorqut-owner files belong to another preparation")


def _codex_block(endpoint: str, helper: str, *, original_final_newline: bool | None = None) -> str:
    config = {"mcp_servers": {SERVER: {"url": endpoint + ROUTE, "http_headers_helper": helper, "required": True}}}
    newline = "unknown" if original_final_newline is None else "yes" if original_final_newline else "no"
    return f"{CODEX_MARKER}\n{CODEX_NEWLINE} {newline}\n" + tomli_w.dumps(config).rstrip("\n") + f"\n{CODEX_END}\n"


def _newline_note(block):
    match = re.search(r"^" + re.escape(CODEX_NEWLINE) + r" (yes|no)$", block, re.MULTILINE)
    return match and match.group(1) == "yes"


def _only_our_server(parsed):
    return set(parsed) == {"mcp_servers"} and set(parsed.get("mcp_servers", {})) == {SERVER}


def _codex_file(path: Path, endpoint: str, helper: str) -> bytes:
    text = _text(path)
    block = _codex_block(endpoint, helper)
    if text is None or not text.strip():
        return block.encode()

    def parse(value, message):
        try:
            return tomllib.loads(value)
        except tomllib.TOMLDecodeError as exc:
            raise _conflict(message) from exc

    parsed = parse(text, "Existing .codex/config.toml is not valid TOML and needs reconciliation")
    start, end = text.find(CODEX_MARKER), text.find(CODEX_END)
    if (text.count(CODEX_MARKER) > 1 or text.count(CODEX_END) > 1
            or (start < 0 and end >= 0) or (start >= 0 and end >= 0 and end < start)):
        raise _conflict("Existing .codex/config.toml has an unbalanced owner-session block and needs reconciliation")
    if start >= 0:
        if end < 0:  # older preparations had only the start marker, in a file holding just this server
            if not _only_our_server(parsed):
                raise _conflict("Existing owner-session Codex configuration needs reconciliation")
            return block.encode()
        stop = end + len(CODEX_END)
        block = _codex_block(endpoint, helper, original_final_newline=_newline_note(text[start:stop]))
        candidate = text[:start] + block + text[stop + 1:]
    else:
        servers = parsed.get("mcp_servers", {})
        if isinstance(servers, dict) and SERVER in servers:
            raise _conflict(f"Existing .codex/config.toml already owns the {SERVER} server name")
        newline = text.endswith("\n")
        candidate = (text + ("\n" if newline else "\n\n")
                     + _codex_block(endpoint, helper, original_final_newline=newline))
    parse(candidate, "Existing .codex/config.toml cannot accept the owner-session block")
    return candidate.encode()


def _receipt(root: Path):
    """The registration of a root, or None; ``ValueError`` when damaged."""
    text = _text(root / REGISTRATION, strict=False)
    return json.loads(text) if text is not None else None


def build_projection(*, project, endpoint, roots, label, prepared_at=None, owner_name=None) -> Projection:
    """Plan every root's bytes, raising before anything is written."""
    endpoint = service_url(endpoint)
    roots = [Path(root) for root in roots]
    prepared_at = prepared_at or utc_now()
    block = instruction_block(project, endpoint, owner_name)
    files = {}
    for root in roots:
        helper = _programs.quote(str(root / HEADERS))
        _managed_directory_conflict(root, project)
        if any(path_has_symlink(root / name) for name in (CREDENTIAL, HEADERS, REGISTRATION)):
            raise _conflict("Owner-session files cannot follow a symbolic link")
        ignore = _gitignore_file(root / ".gitignore")
        try:
            previous = _receipt(root)
        except ValueError:
            previous = None
        added = ignore is not None or isinstance(previous, dict) and previous.get("gitignore_added") is True
        planned = files[root] = {
            HEADERS: HEADERS_SCRIPT.encode(),
            REGISTRATION: _json_bytes({
                "version": VERSION, "endpoint": endpoint, "project_id": project["id"],
                "project_slug": project["slug"], "project_name": project["name"], "label": label, "root": str(root),
                "prepared_at": prepared_at, "gitignore_added": added}),
            ".mcp.json": _mcp_file(root / ".mcp.json", endpoint, helper),
        }
        planned.update((name, _instruction_file(root / name, block)) for name in INSTRUCTION_FILES)
        if ignore is not None:
            planned[".gitignore"] = ignore
        planned[CODEX_CONFIG] = _codex_file(root / CODEX_CONFIG, endpoint, helper)
    return Projection(files, {
        "version": VERSION, "endpoint": endpoint, "label": label, "prepared_at": prepared_at,
        "project_id": project["id"], "project_slug": project["slug"], "top_root": str(roots[0]),
        "roots": [str(root) for root in roots]})


def _write(path: Path, data: bytes, mode: int = 0o644) -> None:
    if path_has_symlink(path):
        raise _conflict("Owner-session preparation cannot follow a symbolic link")
    safe_io.atomic_write(path, data, mode=mode, enforce_mode=mode != 0o644)


def _load_bundle(path) -> dict:
    path = Path(path)
    if path_has_symlink(path) or not path.is_file():
        raise _bad_bundle("Owner-session bundle is missing")
    try:
        value = json.loads(safe_io.read_bytes(path, limit=64 * 1024, private=True))
    except (OSError, ValueError) as exc:
        raise _bad_bundle("Owner-session bundle is not valid JSON") from exc
    required = {"version", "endpoint", "project", "label", "token"}
    if (not isinstance(value, dict) or value.get("version") != VERSION
            or not required <= set(value) or set(value) - required - {"owner_name"}):
        raise _bad_bundle("Unsupported owner-session bundle")
    owner_name = value.get("owner_name")
    if owner_name is not None and owner_label(owner_name) is None:
        raise _bad_bundle("Owner-session bundle has an invalid owner name")
    try:
        endpoint = service_url(value["endpoint"])
    except (DomainError, TypeError) as exc:
        raise _bad_bundle("Owner-session bundle has an invalid endpoint") from exc
    project, label, token = value["project"], value["label"], value["token"]
    if (not isinstance(project, dict) or set(project) != {"id", "slug", "name"}
            or any(not isinstance(item, str) or not item.strip() for item in project.values())):
        raise _bad_bundle("Owner-session bundle has invalid project identity")
    if not isinstance(label, str) or not label.strip() or len(label) > 200 or "\n" in label:
        raise _bad_bundle("Owner-session bundle has an invalid machine label")
    if not isinstance(token, str) or not TOKEN_PATTERN.fullmatch(token):
        raise _bad_bundle("Owner-session bundle has an invalid credential token")
    return {"version": VERSION, "endpoint": endpoint, "project": project, "label": label.strip(), "token": token,
            "owner_name": owner_label(owner_name)}


def _bundle_path(path) -> Path:
    path = Path(path)
    if not path.is_absolute() or ".." in path.parts or path.name in {"", ".", ".."}:
        raise _invalid("The bundle path must be an absolute file path without parent components")
    if path_has_symlink(path):
        raise _conflict("The bundle path must not follow a symbolic link")
    _require_directory(path.parent, "bundle parent")
    for folder in path.parents:
        marker = folder / ".git"
        if marker.is_file() or marker.is_symlink() or (marker.is_dir() and any(marker.iterdir())):
            raise _invalid("The private bundle must be written outside a Git worktree")
    if path.exists():
        raise _conflict("The bundle output already exists; choose a new private path")
    return path


def issue_bundle(database, *, project, endpoint, label=None, output) -> dict:
    """Issue a credential on the Qorqut host and save it in a portable private bundle."""
    endpoint = service_url(endpoint)
    label = label or platform.node()
    output = _bundle_path(output)
    record = resolve_project(database, project)
    token = owner_sessions.issue_credential(database, project_id=record["id"], label=label, endpoint=endpoint)
    payload = {"version": VERSION, "endpoint": endpoint, "project": record, "label": label, "token": token}
    if owner_name := resolve_owner_name(database):
        payload["owner_name"] = owner_name
    _write(output, _json_bytes(payload), 0o600)
    return {"version": VERSION, "endpoint": endpoint, "project_id": record["id"], "project_slug": record["slug"],
            "project_name": record["name"], "label": label, "bundle": str(output)}


def _install_projection(projection: Projection, token: str, project_name: str, roots) -> dict:
    for root, planned in projection.files.items():
        safe_io.mkdir(root / DIRECTORY)
        for name, body in sorted(planned.items()):
            _write(root / name, body, MODES.get(name, 0o644))
        _write(root / CREDENTIAL, (token + "\n").encode(), MODES[CREDENTIAL])
    return {**projection.metadata, "project_name": project_name, "launch": launch_instructions(roots)}


def install_bundle(bundle, *, code_root, nested=(), outside_roots=()) -> dict:
    """Needs no database."""
    bundle = _load_bundle(bundle)
    roots = resolve_roots(code_root, nested, outside_roots)
    projection = build_projection(project=bundle["project"], endpoint=bundle["endpoint"], roots=roots,
                                  label=bundle["label"], owner_name=bundle["owner_name"])
    return _install_projection(projection, bundle["token"], bundle["project"]["name"], roots)


def launch_instructions(roots) -> dict:
    return {client: [f"cd {_programs.quote(str(root))} && {client}" for root in roots]
            for client in ("claude", "codex")}


def prepare(database, *, project, code_root, nested=(), outside_roots=(), endpoint, label=None) -> dict:
    endpoint = service_url(endpoint)
    label = label or platform.node()
    roots = resolve_roots(code_root, nested, outside_roots)
    record = resolve_project(database, project)
    projection = build_projection(project=record, endpoint=endpoint, roots=roots, label=label,
                                  owner_name=resolve_owner_name(database))
    # Issuance requires an enabled, active project and revokes this label's previous credential; conflicts are ruled out.
    token = owner_sessions.issue_credential(database, project_id=record["id"], label=label, endpoint=endpoint,
                                            roots=[str(root) for root in roots])
    return _install_projection(projection, token, record["name"], roots)


def _remove_empty(path: Path) -> None:
    try:
        safe_io.remove_empty_tree(path)
    except (OSError, DomainError):
        pass


def _rewrite_or_unlink(path: Path, data: bytes | None) -> None:
    if data is None:
        safe_io.unlink(path, missing_ok=True)
    else:
        _write(path, data)


def _remove_mcp_entry(root: Path) -> None:
    path = root / ".mcp.json"
    text = _text(path, strict=False)
    if text is None:
        return
    try:
        document = json.loads(text)
    except ValueError:
        return  # damaged content is never rewritten
    servers = document.get("mcpServers") if isinstance(document, dict) else None
    if not isinstance(servers, dict) or SERVER not in servers:
        return
    entry = servers[SERVER]
    if (not isinstance(entry, dict) or entry.get("type") != "http"
            or entry.get("headersHelper") != _programs.quote(str(root / HEADERS))):
        return
    servers = {name: value for name, value in servers.items() if name != SERVER}
    empty = not servers and set(document) == {"mcpServers"}
    _rewrite_or_unlink(path, None if empty else _json_bytes({**document, "mcpServers": servers}))


def _remove_block(path: Path) -> None:
    text = _text(path, strict=False)
    if text is None:
        return
    start, end = text.find(BLOCK_START), text.find(BLOCK_END)
    if start < 0 or end < start:
        return
    head, tail = text[:start], text[end + len(BLOCK_END):]
    # An appended block also loses the blank line added before it.
    rest = head.rstrip("\n") + "\n" if not tail.strip() else head + tail
    _rewrite_or_unlink(path, rest.encode() if (head + tail).strip() else None)


def _remove_gitignore_entry(root: Path) -> None:
    path = root / ".gitignore"
    text = _text(path, strict=False)
    if text is None or GITIGNORE_ENTRY not in text.splitlines():
        return
    try:
        registration = _receipt(root)
    except ValueError:
        return
    if not isinstance(registration, dict) or registration.get("gitignore_added") is not True:
        return
    lines = [line for line in text.splitlines() if line != GITIGNORE_ENTRY]
    _rewrite_or_unlink(path, ("\n".join(lines) + "\n").encode() if any(line.strip() for line in lines) else None)


def _remove_codex(root: Path) -> bool:
    path = root / CODEX_CONFIG
    text = _text(path, strict=False)
    if text is None:
        return False
    start, end = text.find(CODEX_MARKER), text.find(CODEX_END)
    if start >= 0 and end < 0:  # legacy file: removed only when its shape proves it is ours
        if start != 0:
            return False
        try:
            parsed = tomllib.loads(text)
        except tomllib.TOMLDecodeError:
            return False
        if not _only_our_server(parsed):
            return False
        remainder = ""
    elif start < 0 or text.count(CODEX_MARKER) > 1 or text.count(CODEX_END) > 1 or end < start:
        return False
    else:
        stop = end + len(CODEX_END)
        head, tail = text[:start], text[stop:]
        if head.endswith("\n\n"):
            # One newline was added after a final newline, two otherwise: restore the exact bytes.
            head = head[:-(1 if _newline_note(text[start:stop]) else 2)]
        remainder = head + tail.removeprefix("\n")
    if remainder.strip():
        _write(path, remainder.encode())
    else:
        safe_io.unlink(path, missing_ok=True)
        _remove_empty(root / ".codex")
    return True


def remove(*, code_root, nested=(), outside_roots=()) -> dict:
    """Delete only owned files and entries."""
    roots = resolve_roots(code_root, nested, outside_roots)
    removed = []
    for root in roots:
        _remove_mcp_entry(root)
        for name in INSTRUCTION_FILES:
            _remove_block(root / name)
        _remove_gitignore_entry(root)
        for name in (CREDENTIAL, HEADERS, REGISTRATION):
            path = root / name
            if not path_has_symlink(path) and path.is_file():
                safe_io.unlink(path, missing_ok=True)
                removed.append(str(path))
        _remove_empty(root / DIRECTORY)
        if _remove_codex(root):
            removed.append(str(root / CODEX_CONFIG))
    return {"roots": [str(root) for root in roots], "removed": removed}


def revoke(database, *, project, label) -> dict:
    from qorqut_operations.application.engine import Application

    record = resolve_project(database, project)
    revoked = 0
    with database.transaction() as uow:
        Application.ensure_writes_open(uow)
        installation = uow.repository("installation").get("service")
        owner_id = installation["owner_principal_id"] if installation else None
        if not owner_id:
            raise DomainError("unauthenticated", "An active installation owner must be registered")
        for row in uow.connection.execute(
                "SELECT id, metadata_json, revision FROM credentials WHERE principal_id=? AND revoked_at IS NULL",
                (owner_id,)).fetchall():
            binding = owner_sessions.credential_binding(row["metadata_json"])
            if binding and binding["project_id"] == record["id"] and (label is None or binding.get("label") == label):
                uow.repository("credentials").update(row["id"], {"revoked_at": utc_now()},
                                                     expected_revision=row["revision"])
                revoked += 1
    return {"project_id": record["id"], "project_slug": record["slug"], "label": label, "revoked": revoked}


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m qorqut.bootstrap.owner_prepare",
                                     description="Owner-invoked preparation for owner-directed code sessions")
    commands = parser.add_subparsers(dest="command", required=True)

    def command(name, help_text, *groups, **options):
        sub = commands.add_parser(name, help=help_text, **options)
        if "instance" in groups:
            from qorqut.service.instance_arguments import add_instance_arguments
            add_instance_arguments(sub)
        if "project" in groups:
            sub.add_argument("--project", required=True, help="Project UUID or slug")
        if "root" in groups:
            sub.add_argument("--root", required=True, help="Absolute top code root to prepare")
            sub.add_argument("--nested", action="append", default=[],
                             help="Relative nested repository root inside the code root (repeatable)")
            sub.add_argument("--outside-root", action="append", default=[],
                             help="Absolute checkout outside the code tree (repeatable, explicit)")
        return sub

    def credential_options(sub):
        sub.add_argument("--endpoint", required=True, help="Qorqut service URL, for example http://host:1049")
        sub.add_argument("--label", default=platform.node(), help="Machine label for this credential")

    credential_options(command("prepare", "Prepare Claude and Codex integration for the given roots",
                               "instance", "project", "root"))
    issued = command("issue", "Issue a portable private bundle on the Qorqut host", "instance", "project",
                     aliases=["issue-bundle"])
    credential_options(issued)
    issued.add_argument("--output", required=True, help="Absolute private bundle path outside the code tree")
    installed = command("install", "Install a previously issued bundle without a database", "root",
                        aliases=["install-bundle"])
    installed.add_argument("--bundle", required=True, help="Absolute path to the private issuance bundle")
    command("remove", "Remove only the owned files and entries", "root")
    revocation = command("revoke", "Revoke this label's owner-session credentials", "instance", "project")
    revocation.add_argument("--label", default=platform.node(), help="Machine label to revoke")
    return parser


def main(argv=None) -> int:
    args = _parser().parse_args(argv)
    from qorqut.composition.assembly import host_assembly, open_database
    from qorqut.composition.extension_tables import recorded
    from qorqut.service.changes import ChangeFeed
    from qorqut.service.instance_arguments import instance_paths_from_arguments

    def database():  # opens the existing database: never initializes, migrates or starts anything
        paths = instance_paths_from_arguments(args, required=())
        return open_database(paths, host_assembly(ChangeFeed(), tables=recorded(paths.database)))

    def done(verb, result):
        print(f"{verb} {result['project_slug']} ({result['project_id']}) as {result['label']}.")

    def roots(result):
        for root in result["roots"]:
            print("  root: " + root)

    try:
        if args.command == "prepare":
            result = prepare(database(), project=args.project, code_root=args.root, nested=args.nested,
                             outside_roots=args.outside_root, endpoint=args.endpoint, label=args.label)
            done("Prepared", result)
            roots(result)
            for client in ("claude", "codex"):
                print(f"Launch ({client}):")
                for line in result["launch"][client]:
                    print("  " + line)
        elif args.command in {"issue", "issue-bundle"}:
            result = issue_bundle(database(), project=args.project, endpoint=args.endpoint, label=args.label,
                                  output=args.output)
            done("Issued", result)
            print("  private bundle: " + result["bundle"])
        elif args.command in {"install", "install-bundle"}:
            result = install_bundle(args.bundle, code_root=args.root, nested=args.nested,
                                    outside_roots=args.outside_root)
            done("Installed", result)
            roots(result)
        elif args.command == "remove":
            result = remove(code_root=args.root, nested=args.nested, outside_roots=args.outside_root)
            print(f"Removed owner-session files from {len(result['roots'])} root(s).")
        else:
            result = revoke(database(), project=args.project, label=args.label)
            print(f"Revoked {result['revoked']} owner-session credential(s) for {result['project_slug']}.")
    except DomainError as error:
        print(f"{error.code}: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
