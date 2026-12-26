"""Workspace-bound agent-browser adapter (not a sandbox)."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import stat
import subprocess
import sys
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, build_opener

from qorqut_operations.contracts import DomainError, new_id
from qorqut_operations.storage import safe_io
from qorqut_system import locks, private_files

from . import agent_browser
from .client import BootstrapClient, load_registration, path_has_symlink, write_json_private

RUNTIME_WRAPPER = "run-agent-browser"
SKILL_NAME = "qorqut-role-browser-control"
COMMANDS = frozenset(
    "attach detach goto type click dblclick fill drag hover select upload check uncheck snapshot find eval "
    "dialog-accept dialog-dismiss resize go-back go-forward reload press screenshot pdf tab-list tab-new tab-close "
    "tab-select console observe frame read wait get scroll focus download".split())
GLOBAL_OPTIONS = {"--session", "-s", "--cdp", "--endpoint", "--extension", "--config", "--browser", "--profile",
                  "--persistent", "--headed", "--isolated"}
TARGET_KEYS = {"schema_version", "cdp_endpoint", "runtime_dir"}

OBSERVATION_DEFAULT_BUDGET = 4000  # budgets count characters of the JSON answer
OBSERVATION_MIN_BUDGET = 1000
OBSERVATION_MAX_BUDGET = 24000
OBSERVATION_DEFAULT_DEPTH = 3
OBSERVATION_MAX_DEPTH = 20
OBSERVATION_EVIDENCE_LIMIT = 32 * 1024 * 1024
_MODES = ("overview", "find", "region", "values", "table")
_HANDLE = re.compile(r"^observation-[0-9a-f]{16}\.yml$")
_NUMBERS = {
    "budget": (OBSERVATION_MIN_BUDGET, OBSERVATION_MAX_BUDGET,
               f"Observation budget must be between {OBSERVATION_MIN_BUDGET} and {OBSERVATION_MAX_BUDGET} characters."),
    "offset": (0, float("inf"), "Observation offset must not be negative."),
    "depth": (0, OBSERVATION_MAX_DEPTH, f"Observation depth must be between 0 and {OBSERVATION_MAX_DEPTH}."),
}
_PATTERNS = {"ref": (re.compile(r"^[A-Za-z][0-9]+(?:e[0-9]+)?$"), "Observation ref must look like e2 or f1e3."),
             "observation": (_HANDLE, "Observation handle is invalid; use a handle returned by observe.")}
_OPTION_NAMES = {f"--{name}" for name in (*_NUMBERS, *_PATTERNS, "region")}
_LINE = re.compile(r"^([ \t]*)-\s+(.*)$")
_ROLE = re.compile(r"^([^\s\[\]:]+)")
_QUOTED = re.compile(r'"(?:\\.|[^"\\])*"')
_ATTR = re.compile(r"\[([^\[\]]+)\]")
_REF = re.compile(r"\[ref=([^\]]+)\]")
_STRUCTURE = re.compile(r'"(?:\\.|[^"\\])*"?|[\[\]:]')
_CRITICAL_ROLES = frozenset({"alert", "alertdialog", "dialog", "status"})
_STATE_ATTRS = frozenset({"checked", "selected", "disabled", "invalid", "expanded", "pressed", "required", "readonly"})
# Controls and structural roles that an overview shows at any depth.
_OVERVIEW_ROLES = frozenset(
    "button checkbox combobox gridcell link listbox menuitem option radio searchbox slider spinbutton switch tab "
    "textbox treeitem alert alertdialog columnheader dialog form heading main navigation region row rowgroup status "
    "table".split())


class BrowserError(ValueError):
    pass


class BrowserTimeout(BrowserError):
    """The CLI was killed at its bound; the page may still have changed."""


class BrowserNotConfigured(BrowserError):
    pass


class BrowserConfigurationInvalid(BrowserError):
    pass


@dataclass(frozen=True)
class ObservationRequest:
    mode: str
    query: str | None = None
    budget: int = OBSERVATION_DEFAULT_BUDGET
    offset: int = 0
    depth: int = OBSERVATION_DEFAULT_DEPTH
    region: str | None = None
    ref: str | None = None
    observation: str | None = None


@dataclass
class _Item:
    index: int
    depth: int
    raw: str
    role: str
    name: str
    ref: str | None
    value: str | None
    attrs: dict[str, str | bool]
    parent: int | None
    region: str = ""
    critical: bool = False
    in_alert: bool = False  # some ancestor has a critical role


def _option_value(name, value):
    if name in _NUMBERS:
        low, high, outside = _NUMBERS[name]
        try:
            number = int(value)
        except ValueError as exc:
            raise BrowserError(f"Observation {name} must be an integer.") from exc
        if not low <= number <= high:
            raise BrowserError(outside)
        return number
    if name in _PATTERNS and not _PATTERNS[name][0].fullmatch(value):
        raise BrowserError(_PATTERNS[name][1])
    return value


def parse_observation_args(args: list[str]) -> ObservationRequest:
    if len(args) < 2 or args[0] != "observe":
        raise BrowserError("observe requires a mode: overview, find, region, values or table.")
    mode = args[1].lower()
    if mode not in _MODES:
        raise BrowserError("observe mode must be overview, find, region, values or table.")
    found, rest = {}, list(args[2:])
    while rest:
        token = rest.pop(0)
        if not token.startswith("-"):
            if "query" in found:
                raise BrowserError("observe accepts at most one positional query.")
            found["query"] = token
            continue
        name, separator, value = token.partition("=")
        if name in GLOBAL_OPTIONS or token.startswith("-s="):
            raise BrowserError("Browser target, config and session overrides are disabled.")
        if name not in _OPTION_NAMES:
            raise BrowserError(f"Unsupported observe option: {token}")
        if not separator and rest and not rest[0].startswith("-"):
            value = rest.pop(0)
        elif not value:
            raise BrowserError(f"{name} requires a value.")
        found[name[2:]] = _option_value(name[2:], value)
    if mode == "find" and not found.get("query"):
        raise BrowserError("observe find requires a query.")
    if mode == "region" and not any(found.get(key) for key in ("query", "region", "ref")):
        raise BrowserError("observe region requires a query, --region or --ref.")
    return ObservationRequest(mode, **found)


def _unquote(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] == '"':
        try:
            parsed = json.loads(value)
        except ValueError:
            parsed = None
        return parsed if isinstance(parsed, str) else value[1:-1]
    return value


def _split_value(text: str, role: str) -> tuple[str, str | None]:
    """Split at the first colon outside quotes and brackets."""
    depth = 0
    for match in _STRUCTURE.finditer(text):
        token = match.group()
        if token == "[":
            depth += 1
        elif token == "]":
            depth = max(0, depth - 1)
        elif token == ":" and not depth:
            prefix = text[:match.start()].rstrip()
            if role == "text" and prefix == role:  # a text node is ``text: Label``
                return text, None
            return prefix, text[match.end():].strip() or None
    return text.strip(), None


def _attrs(text: str) -> dict[str, str | bool]:
    attrs: dict[str, str | bool] = {}
    for token in (found.strip() for found in _ATTR.findall(text)):
        if token.startswith("ref="):
            continue
        key, separator, value = token.partition("=")
        if separator:
            value = _unquote(value)
            attrs[key] = value.lower() == "true" if value.lower() in {"true", "false"} else value
        elif token:
            attrs[token] = True
    return attrs


def _label(item: _Item) -> str:
    if not item.name and item.role in {"generic", "group", "none"}:
        return ""
    return item.role + (":" + item.name if item.name else "")


def _parse_item(content: str, index: int, parent: _Item | None) -> _Item:
    match = _ROLE.match(content)
    role = match.group(1).lower() if match else "generic"
    descriptor, value = _split_value(content, role)
    if role == "text" and content.startswith("text:"):
        name, value = content.partition(":")[2].strip(), None
    elif role == "text" and descriptor.strip() == "text":
        name, value = value or "", None
    elif quoted := _QUOTED.search(descriptor):
        name = _unquote(quoted.group(0))
    else:
        remainder = descriptor[len(match.group(0)):].strip() if match else descriptor
        name = _ATTR.sub("", remainder).strip()
    ref = _REF.search(content)
    item = _Item(index, 0, content, role, name, ref.group(1) if ref else None,
                 _unquote(value) if value is not None else None, _attrs(content), None)
    if parent:
        item.parent, item.depth = parent.index, parent.depth + 1
        item.region = " / ".join(filter(None, (parent.region, _label(parent))))
        item.in_alert = parent.in_alert or parent.role in _CRITICAL_ROLES
    item.critical = role in _CRITICAL_ROLES or item.in_alert or "invalid" in item.attrs
    return item


def _parse_snapshot(text: str) -> list[_Item]:
    items, stack = [], []  # stack: (indent width, item)
    for line in text.splitlines():
        match = _LINE.match(line)
        if not match:
            continue
        indent = len(match[1].replace("\t", "    "))
        while stack and indent <= stack[-1][0]:
            stack.pop()
        item = _parse_item(match[2], len(items), stack[-1][1] if stack else None)
        items.append(item)
        stack.append((indent, item))
    # A combobox shows its selected option, which the CLI prints on a nested line.
    for item in items:
        if item.role not in {"combobox", "listbox"} or item.value:
            continue
        for child in items[item.index + 1:]:
            if child.depth <= item.depth:
                break
            if child.role == "option" and child.attrs.get("selected") is True:
                item.value = child.name
                break
    return items


def _within(items: list[_Item], roots) -> set[int]:
    """The roots and all their descendants."""
    result = set()
    for root in roots:
        result.add(root)
        for item in items[root + 1:]:
            if item.depth <= items[root].depth:
                break
            result.add(item.index)
    return result


def _with_ancestors(items: list[_Item], indexes: set[int]) -> set[int]:
    result = set(indexes)
    for index in indexes:
        while (index := items[index].parent) is not None:
            result.add(index)
    return result


def _select(items: list[_Item], request: ObservationRequest) -> tuple[list[_Item], int]:
    """``(items in output order, number left out of scope)``; critical items come first and are never scoped out."""
    referenced = []
    if request.ref:
        referenced = [item.index for item in items if item.ref == request.ref][:1]
        if not referenced:
            raise BrowserError(f"Observation ref {request.ref} was not found in the evidence artifact.")

    def matching(query):
        needle = query.casefold()
        return {item.index for item in items if needle in "\n".join(filter(None, (
            item.raw, item.role, item.name, item.value or "", item.region))).casefold()}

    def in_region(text):
        needle = text.casefold()
        return {item.index for item in items if needle in (_label(item) + " / " + item.region).casefold()}

    mode, query = request.mode, request.query
    if mode == "overview":
        selected = _with_ancestors(items, {item.index for item in items if item.depth <= request.depth
                                           or item.role in _OVERVIEW_ROLES or item.critical})
    elif mode == "find":
        selected = _with_ancestors(items, matching(query or ""))
    elif mode == "region":
        selected = _within(items, referenced)
        if scope := query or request.region:
            selected |= _within(items, in_region(scope))
        selected = _with_ancestors(items, selected)
    elif mode == "values":
        selected = {item.index for item in items
                    if item.value is not None or any(key in item.attrs for key in _STATE_ATTRS)}
        if query:
            selected = _with_ancestors(items, selected & _within(items, matching(query)))
    else:  # table
        if query:
            matches, roots = matching(query), set()
            for index in matches:
                while index is not None and items[index].role != "table":
                    index = items[index].parent
                if index is not None:
                    roots.add(index)
            selected = _within(items, roots) if roots else matches
        else:
            selected = _within(items, [item.index for item in items if item.role == "table"])
        selected = _with_ancestors(items, selected)
    if mode != "region":
        if request.ref:
            selected &= _within(items, referenced)
        if request.region:
            selected &= _within(items, in_region(request.region))
    critical = {item.index for item in items if item.critical}
    ordered = [items[index] for index in [*sorted(critical), *sorted(selected - critical)]]
    return ordered, len(items) - len(selected)


def _public(item: _Item) -> dict:
    result = {"ref": item.ref} if item.ref is not None else {}
    result.update(role=item.role, name=item.name, region=item.region)
    if item.value is not None:
        result["value"] = item.value
    result.update((key, item.attrs[key]) for key in _STATE_ATTRS if key in item.attrs)
    if item.critical:
        result["critical"] = True
    return result


def _read_private_text(path: Path, *, limit: int = OBSERVATION_EVIDENCE_LIMIT) -> str:
    if path_has_symlink(path):
        raise BrowserError("Observation evidence crosses a symbolic link.")
    try:
        descriptor = private_files.open_read(path.parent, path.name)
    except FileNotFoundError as exc:
        raise BrowserError("Observation evidence is missing; request a fresh observe command.") from exc
    except OSError as exc:
        raise BrowserError("Observation evidence cannot be opened safely.") from exc
    try:
        info = private_files.stat_folder(descriptor)
        if not stat.S_ISREG(info.st_mode):
            raise BrowserError("Observation evidence is not an ordinary file.")
        if not private_files.is_private(info):
            raise BrowserError("Observation evidence is not private.")
        with os.fdopen(descriptor, "rb", closefd=False) as stream:
            content = stream.read(limit + 1)
    finally:
        os.close(descriptor)
    if len(content) > limit:
        raise BrowserError("Observation evidence exceeds the safe size limit; the full artifact remains available for "
                           "operator recovery.")
    try:
        return content.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise BrowserError("Observation evidence is not valid UTF-8.") from exc


def _reference(workspace: Path, path: Path) -> str:
    return path.resolve().relative_to(workspace.resolve()).as_posix()


def _observation_paths(directory: Path, handle: str) -> tuple[Path, Path]:
    if not _HANDLE.fullmatch(handle):
        raise BrowserError(_PATTERNS["observation"][1])
    evidence, metadata = directory / handle, directory / (handle[:-4] + ".meta.json")
    if path_has_symlink(evidence) or path_has_symlink(metadata):
        raise BrowserError("Observation evidence crosses a symbolic link.")
    return evidence, metadata


def _cli_metadata(output: str) -> dict[str, str]:
    metadata = {"url": "", "title": ""}
    for line in output.splitlines():
        for prefix, key in (("- Page URL:", "url"), ("- Page Title:", "title")):
            if line.startswith(prefix):
                metadata[key] = line.partition(":")[2].strip()
    return metadata


def _captured_text(value) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return "" if value is None else str(value)


def _error_artifact(directory: Path, output: str) -> Path | None:
    path = directory / ("observation-error-" + secrets.token_hex(8) + ".txt")
    try:
        safe_io.atomic_write(path, output.encode("utf-8", errors="replace"), mode=0o600, enforce_mode=True)
        return path
    except (DomainError, OSError, ValueError):
        return None


def _encode(payload: dict) -> str:
    """Compact JSON whose own size is recorded in ``budget``, iterated until the figures settle."""
    budget = payload.get("budget")
    for _ in range(8 if budget is not None else 0):
        encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        chars, tokens = len(encoded), (len(encoded) + 3) // 4
        if budget.get("chars") == chars and budget.get("estimatedTokens") == tokens:
            return encoded
        budget["chars"], budget["estimatedTokens"] = chars, tokens
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def _budget(request):
    return {"maxChars": request.budget, "chars": 0, "estimatedTokens": 0, "estimator": "ceil(chars/4)"}


def _observation_error(workspace, directory, request, message, details, code, evidence, capture):
    artifact = _error_artifact(directory, details or message)
    payload = {"status": "failed", "mode": request.mode, "code": "observation_failed", "exit_code": code,
               "message": message[:512], "message_omitted": len(message) > 512, "error_omitted": bool(details),
               "budget": _budget(request)}
    payload["error_artifact"] = None if artifact is None else _reference(workspace, artifact)
    if artifact is None:
        payload["error_artifact_error"] = "The complete error output could not be saved safely."
    if evidence is not None:
        payload["evidence"] = _reference(workspace, evidence)
    encoded = _encode(payload)
    if len(encoded) > request.budget:
        payload["message"] = "Observation failed; inspect the error artifact."
        payload["message_omitted"] = True
        encoded = _encode(payload)
    payload["budget"]["estimatedTokens"] = (len(encoded) + 3) // 4
    encoded = _encode(payload)
    if capture:
        return code, encoded, ""
    print(encoded)
    return code


def _render(workspace: Path, evidence: Path, request: ObservationRequest, metadata: dict, items: list[_Item]) -> str:
    """The answer with as many whole items from ``--offset`` as the budget holds."""
    scoped, excluded = _select(items, request)
    offset = min(request.offset, len(scoped))
    candidates = scoped[offset:]

    def answer(count, oversized=None):
        omitted = len(candidates) - count
        page, page_omitted = {}, []
        for key in ("url", "title"):
            value = str(metadata.get(key, ""))
            if len(value) > 512:
                value = "[omitted; see evidence]"
                page_omitted.append(key)
            page[key] = value
        payload = {"status": "ok", "mode": request.mode, "observation": evidence.name, "page": page,
                   "items": [_public(item) for item in candidates[:count]], "offset": request.offset,
                   "omitted": omitted, "excluded": excluded, "total": len(items),
                   "evidence": _reference(workspace, evidence), "budget": _budget(request)}
        if omitted and oversized is None:
            payload["next"] = offset + count
        if omitted:
            payload["omitted_reason"] = (
                "item exceeds the available budget; inspect evidence or retry with a larger --budget" if oversized
                else "budget; whole items are retained in the evidence artifact")
        if critical := sum(item.critical for item in candidates[count:]):
            payload["critical_omitted"] = critical
        if oversized is not None:
            payload["oversized_item"] = {"index": oversized.index, "role": oversized.role,
                                         **({"ref": oversized.ref} if oversized.ref else {}),
                                         "recovery": "Inspect evidence or retry with a larger --budget."}
            payload["pagination_stalled"] = True
        if page_omitted:
            payload["page_omitted"] = page_omitted
        encoded = _encode(payload)
        if len(encoded) > request.budget and not count:
            payload["page"] = {}
            payload["page_omitted"] = sorted(set(page_omitted) | {"url", "title"})
            encoded = _encode(payload)
        payload["budget"]["estimatedTokens"] = (len(encoded) + 3) // 4
        return _encode(payload)

    count = 0
    while count < len(candidates) and len(answer(count + 1)) <= request.budget:
        count += 1
    return answer(count, candidates[0] if candidates and not count else None)


class _Failure(BrowserError):
    def __init__(self, message, details="", code=2):
        super().__init__(message)
        self.details, self.code = details, code


def _stored_snapshot(directory, handle):
    evidence, metadata_path = _observation_paths(directory, handle)
    snapshot = _read_private_text(evidence)
    metadata = json.loads(_read_private_text(metadata_path, limit=1024 * 1024))
    expected = metadata.get("sha256") if isinstance(metadata, dict) else None
    if not isinstance(expected, str) or hashlib.sha256(snapshot.encode()).hexdigest() != expected:
        raise BrowserError("Observation evidence changed; request a fresh observe command.")
    page = metadata.get("page", {})
    if not isinstance(page, dict):
        raise BrowserError("Observation metadata is invalid; request a fresh observe command.")
    return evidence, snapshot, page


def _save_evidence(output, evidence, metadata_path):
    answer = json.loads(output)
    if not answer.get("success"):
        raise BrowserError(str(answer.get("error", "Snapshot failed")))
    text = answer.get("data", {}).get("snapshot")
    if not isinstance(text, str):
        raise BrowserError("agent-browser returned no snapshot")
    private_files.create_entry(evidence.parent, evidence.name, text.encode("utf-8"), mode=0o666, sync=False)
    if path_has_symlink(evidence):
        raise BrowserError("Browser observation wrote a symbolic link instead of evidence.")
    descriptor = private_files.open_read(evidence.parent, evidence.name)
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise BrowserError("Browser observation did not write an ordinary evidence file.")
        private_files.set_private(descriptor, mode=0o600)
        with os.fdopen(descriptor, "rb", closefd=False) as stream:
            content = stream.read(OBSERVATION_EVIDENCE_LIMIT + 1)
    finally:
        os.close(descriptor)
    if len(content) > OBSERVATION_EVIDENCE_LIMIT:
        raise BrowserError("Browser observation evidence exceeds the safe size limit.")
    snapshot = content.decode("utf-8")
    if not snapshot.strip():
        raise BrowserError("Browser observation produced an empty evidence artifact.")
    page = _cli_metadata(output)
    write_json_private(metadata_path, {"schema_version": 1, "observation": evidence.name,
                                       "sha256": hashlib.sha256(content).hexdigest(), "page": page})
    return evidence, snapshot, page


def _fresh_snapshot(executable, session, directory, env, pinned):
    command = agent_browser.command(executable, session, env["QORQUT_OBSERVATION_CDP"], directory, ["snapshot"],
                                    pinned=pinned)
    command.insert(1, "--json")
    evidence, metadata_path = _observation_paths(directory, "observation-" + secrets.token_hex(8) + ".yml")
    try:
        completed = subprocess.run(command, cwd=directory, env=env, timeout=45, check=False, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, text=True)
    except subprocess.TimeoutExpired as exc:
        raise _Failure("Browser observation timed out; inspect the page before retrying.",
                       _captured_text(exc.stdout) + "\n--- stderr ---\n" + _captured_text(exc.stderr)) from exc
    except OSError as exc:
        raise _Failure("Could not execute the installed browser runtime.", str(exc)) from exc
    code = getattr(completed, "returncode", 2)
    stdout, stderr = (_captured_text(getattr(completed, name, "")) for name in ("stdout", "stderr"))
    streams = stdout + "\n--- stderr ---\n" + stderr
    if code:
        try:
            reported = json.loads(stdout).get("error")  # with --json the runtime's message is here
        except (ValueError, AttributeError):
            reported = None
        message = (reported if isinstance(reported, str) and reported
                   else stderr.strip() or stdout.strip() or "agent-browser snapshot failed.")
        raise _Failure(agent_browser.explain(message, pinned), streams, code)
    try:
        return _save_evidence(stdout, evidence, metadata_path)
    except (DomainError, OSError, ValueError) as exc:
        raise _Failure(str(exc), streams + "\n--- observation error ---\n" + str(exc)) from exc


def _run_observation(workspace: Path, directory: Path, executable: Path, session: str,
                     request: ObservationRequest, env: dict[str, str], capture=False, pinned=False):
    evidence = None  # named in an error only once a usable snapshot exists
    try:
        if request.observation:
            found, snapshot, page = _stored_snapshot(directory, request.observation)
        else:
            found, snapshot, page = _fresh_snapshot(executable, session, directory, env, pinned)
        evidence = found
        parsed = _parse_snapshot(snapshot)
        if not parsed:
            raise BrowserError("Browser observation evidence is empty or not a recognized accessibility snapshot.")
        encoded = _render(workspace, evidence, request, page, parsed)
        if not capture:
            print(encoded)
    except (OSError, ValueError) as exc:
        details, code = (exc.details, exc.code) if isinstance(exc, _Failure) else ("", 2)
        return _observation_error(workspace, directory, request, str(exc), details, code, evidence, capture)
    return (0, encoded, "") if capture else 0


def _target_record(workspace: Path) -> dict:
    """The saved target, validated for shape only. ``"shared": true`` marks the installation's Shared browser."""
    try:
        target = json.loads((workspace / ".qorqut/browser.json").read_text())
    except FileNotFoundError as exc:
        raise BrowserNotConfigured(
            "Browser is not configured. Ask the operator to install this workspace's browser target.") from exc
    except (OSError, ValueError) as exc:
        raise BrowserConfigurationInvalid("Browser target file is unreadable or not valid JSON.") from exc
    if (not isinstance(target, dict) or set(target) - {"shared"} != TARGET_KEYS
            or target.get("shared", True) is not True
            or type(target["schema_version"]) is not int or target["schema_version"] != 1):
        raise BrowserConfigurationInvalid("Invalid browser target configuration (expected schema version 1).")
    endpoint = target["cdp_endpoint"]
    if not isinstance(endpoint, str) or not isinstance(target["runtime_dir"], str):
        raise BrowserConfigurationInvalid("Browser endpoint and runtime directory must be strings.")
    try:
        url = urlsplit(endpoint)
        valid = (url.scheme == "http" and url.hostname in {"127.0.0.1", "::1"} and url.port is not None
                 and url.port > 0 and not url.username and not url.password and url.path in {"", "/"}
                 and not url.query and not url.fragment)
    except ValueError:
        valid = False
    if not valid:
        raise BrowserConfigurationInvalid("Browser CDP must be an explicit loopback HTTP endpoint with a port.")
    return {**target, "cdp_endpoint": endpoint.rstrip("/")}


def read_target(workspace: Path) -> tuple[str, str]:
    target = _target_record(workspace)
    return target["cdp_endpoint"], target["runtime_dir"]


def target_shared(workspace: Path) -> bool:
    try:
        return "shared" in _target_record(workspace)
    except BrowserError:
        return False


def load_target(workspace: Path) -> tuple[str, Path]:
    """No fallback browser: an operator must configure the workspace."""
    endpoint, runtime = read_target(workspace)
    try:
        return endpoint, runtime_executable(runtime)
    except BrowserError as exc:
        raise BrowserConfigurationInvalid(str(exc)) from exc


def installed_runtime():
    from qorqut.native_paths import installed_executable
    executable = installed_executable("agent-browser", override="QORQUT_AGENT_BROWSER_EXECUTABLE")
    if not executable:
        raise BrowserError("Install agent-browser and make it available on PATH, or set "
                           "QORQUT_AGENT_BROWSER_EXECUTABLE to its absolute executable path.")
    return executable


def _executable(path: Path) -> bool:
    return path.is_file() and os.access(path, os.X_OK)


def runtime_executable(runtime):
    """Accepts a legacy managed runtime directory or a user-installed executable."""
    root = Path(runtime)
    if not root.is_absolute():
        raise BrowserError("Browser runtime directory or executable must be absolute.")
    from .features import browser_supported
    if root.is_file():
        if not os.access(root, os.X_OK):
            raise BrowserError("The configured agent-browser command is not executable.")
        if not browser_supported(root, root.parent):
            raise BrowserError("The installed agent-browser lacks the required scoped command contract.")
        return root
    try:
        package = json.loads((root / "node_modules/agent-browser/package.json").read_text())
        if package.get("name") != "agent-browser" or not isinstance(package.get("version"), str):
            raise ValueError("invalid package metadata")
    except (OSError, ValueError, AttributeError) as exc:
        raise BrowserError("Browser runtime package metadata is unavailable.") from exc
    executable = root / RUNTIME_WRAPPER
    if os.path.lexists(executable):
        # A bundled-Node runtime fails closed when incomplete instead of picking up the host's Node.
        if not _executable(executable):
            raise BrowserError("The browser runtime's agent-browser wrapper is not an executable file.")
        if not _executable(root / "node/bin/node"):
            raise BrowserError("The browser runtime's bundled Node is missing or not executable; rebuild the runtime "
                               "(tools/browser/build_runtime.py). The host Node is never used.")
        if not (root / "node_modules/agent-browser/bin/agent-browser.js").is_file():
            raise BrowserError("The browser runtime's agent-browser package is incomplete; rebuild the runtime.")
    else:
        executable = root / "node_modules/.bin/agent-browser"
        if not _executable(executable):
            raise BrowserError("The installed agent-browser executable is unavailable.")
    if not browser_supported(executable, root):
        raise BrowserError("Browser runtime lacks the scoped command contract")
    return executable


def runtime_directory(executable):
    """The reference to save for an executable: inverse of ``runtime_executable``."""
    executable = Path(executable)
    if (executable.name == RUNTIME_WRAPPER
            and (executable.parent / "node_modules/agent-browser/package.json").is_file()):
        return executable.parent
    if executable.parent.name == ".bin" and executable.parent.parent.name == "node_modules":
        return executable.parent.parent.parent
    return executable


def preflight(endpoint: str) -> None:
    # An empty-URL tab makes Playwright wait forever. Only inspect: never touch an owner's tab.
    try:
        with build_opener(ProxyHandler({})).open(endpoint + "/json/list", timeout=5) as response:
            pages = json.load(response)
        if not isinstance(pages, list) or not all(isinstance(page, dict) for page in pages):
            raise ValueError("invalid target list")
    except (OSError, ValueError) as exc:
        raise BrowserError("Configured Chrome is unavailable or CDP did not respond. No browser was launched.") from exc
    if any(page.get("type") == "page" and page.get("url") in {"", ":"} for page in pages):
        raise BrowserError("Chrome has an uninitialized empty-URL tab that blocks Playwright attachment. "
                           "Ask the owner to navigate that tab to about:blank, then retry attach. No tabs were changed.")


def validate_arguments(args: list[str]) -> None:
    """Refuse a command that cannot run, before anything starts."""
    try:
        args = agent_browser.normalize_arguments(args)
    except ValueError as exc:
        raise BrowserError(str(exc)) from exc
    if not args or args[0] not in COMMANDS:
        raise BrowserError(agent_browser.refusal(args[0] if args else None, COMMANDS))
    if args[0] in {"attach", "detach"} and len(args) != 1:
        raise BrowserError("attach/detach take no arguments; the workspace selects the target.")
    if any(arg.split("=", 1)[0] in GLOBAL_OPTIONS or arg.startswith("-s=") for arg in args[1:]):
        raise BrowserError("Browser target, config and session overrides are disabled.")
    if args[0] == "observe":
        parse_observation_args(args)
        return
    try:
        if args[0] == "download":  # run by the server over the caller's tab; translate refuses it
            agent_browser.download_ref(args[1:])
        else:
            agent_browser.translate(args)
    except ValueError as exc:
        raise BrowserError(str(exc)) from exc


def session_name(workspace: Path, endpoint: str, instance: str = "") -> str:
    """One session per workspace and browser; the captcha command finds the session's tab by it."""
    text = str(workspace.resolve()) + "\n" + endpoint + instance
    return "qorqut-" + hashlib.sha256(text.encode()).hexdigest()[:20]


def upload_arguments(args: list[str], directory: Path) -> list[str]:
    """Name each file by a path Chrome can open itself: a managed Chrome runs outside this process's private mounts,
    where it would silently hand the page an empty file."""
    from qorqut.browser.agent_browsers import outside_private_mounts  # that module imports this one
    files = []
    for value in args[2:]:
        given = os.path.abspath(os.path.join(directory, value))
        path = Path(os.path.realpath(os.path.dirname(given)), os.path.basename(given))  # the file name stays
        if not path.exists():
            raise BrowserError(f"upload: there is no file at {value}. Nothing was sent to the page. Give the absolute "
                               "path of a file that exists.")
        files.append(str(outside_private_mounts(path)))
    return [*args[:2], *files]


def run(workspace: Path, args: list[str], *, target=None, instance="", capture=False, pinned=None):
    """``pinned``: the target is a Chrome that several agents share; None reads it from the workspace's saved target."""
    validate_arguments(args)
    observation = parse_observation_args(args) if args[0] == "observe" else None
    if pinned is None:
        pinned = target is None and target_shared(workspace)
    endpoint, executable = target or load_target(workspace)
    session = session_name(workspace, endpoint, instance)
    directory = workspace / "work/browser" / session
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    if path_has_symlink(directory):
        raise BrowserError("Browser work directory crosses a symbolic link.")
    if args[0] == "upload":
        args = upload_arguments(args, directory)
    env = agent_browser.environment(os.environ)
    with (directory / "command.lock").open("a") as lock:
        try:
            locks.acquire(lock, wait=False)
        except BlockingIOError as exc:
            raise BrowserError("Another browser command is running in this workspace; wait for it to finish.") from exc
        try:
            if args[0] == "attach":
                preflight(endpoint)
            from qorqut.browser import idle_tabs
            idle_tabs.before_command(endpoint, session, pinned)  # reloads a tab unloaded for idleness
            # A new pinned session gets a blank tab at its first command; tab-new would leave that one open for good.
            if pinned and args[0] == "tab-new" and len(args) == 2 and idle_tabs.is_new(session):
                args = ["goto", args[1]]
            if observation is not None:
                env["QORQUT_OBSERVATION_CDP"] = endpoint
                return _run_observation(workspace, directory, executable, session, observation, env, capture=capture,
                                        pinned=pinned)
            try:
                command = agent_browser.command(executable, session, endpoint, directory, args, pinned=pinned)
            except ValueError as exc:
                raise BrowserError(str(exc)) from exc
            try:
                completed = subprocess.run(command, cwd=directory, env=env, timeout=45, check=False,
                                           input=agent_browser.standard_input(args),
                                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                completed = agent_browser.reply(args, completed)
                errors = agent_browser.frame_advice(args, agent_browser.explain(completed.stderr, pinned))
                if capture:
                    return completed.returncode, completed.stdout, errors
                if completed.stdout:
                    print(completed.stdout, end="")
                if errors:
                    print(errors, end="", file=sys.stderr)
                return completed.returncode
            except subprocess.TimeoutExpired as exc:
                raise BrowserTimeout("Browser command timed out; its outcome may be uncertain. Inspect the page before "
                                     "retrying an action.") from exc
            except OSError as exc:
                raise BrowserError("Could not execute the installed browser runtime.") from exc
        finally:
            locks.release(lock)


def run_owner(workspace, args):
    """A command of Ordubashy, reported to the service as browser focus of the caller's own session."""
    import uuid
    if len(args) < 3 or args[0] != "--consumer-id":
        raise BrowserError("Ordubashy: pass --consumer-id <your session inbox UUID> before the browser command.")
    try:
        consumer = str(uuid.UUID(args[1]))
    except ValueError as exc:
        raise BrowserError("Invalid session inbox consumer UUID.") from exc
    arguments = args[2:]
    validate_arguments(arguments)
    registration = load_registration(workspace / ".qorqut/registration.json")
    client = BootstrapClient(registration, timeout=10)
    # .qorqut/browser is the launcher file, so the receipts live beside it.
    receipt = workspace / ".qorqut/browser-owner" / (consumer + ".json")
    try:
        saved = json.loads(safe_io.read_bytes(receipt, limit=8192, private=True))
    except (OSError, ValueError, TypeError):
        saved = {}
    identity = {"registration_id": registration["registration_id"], "consumer_id": consumer}

    def post(body):
        return client.post("/api/agent/focus/browser", body)

    if arguments[0] == "detach":
        if saved.get("turn_id"):
            post({**identity, "command": saved.get("command", "detach"),
                  "command_id": saved.get("command_id", new_id()), "phase": "finished", "turn_id": saved["turn_id"],
                  "lease_id": saved.get("lease_id")})
        write_json_private(receipt, {})
        return 0
    body = {**identity, "command": agent_browser.normalize_arguments(arguments)[0], "command_id": new_id()}
    phase = "running"
    if saved.get("turn_id"):
        phase = "active"
        body.update(turn_id=saved["turn_id"], lease_id=saved.get("lease_id"))
    started = post({**body, "phase": phase})
    focus = started.get("browser_turn") if isinstance(started, dict) else None
    if focus is None and saved.get("turn_id"):
        focus = {"turn": {"id": saved["turn_id"], "lease_id": saved.get("lease_id")}, "target": saved.get("target")}
    target = None
    if isinstance(focus, dict):
        target = focus.get("target")
        write_json_private(receipt, {"turn_id": focus["turn"]["id"], "lease_id": focus["turn"]["lease_id"],
                                     "command": body["command"], "command_id": body["command_id"], "target": target})
    code = 2
    try:
        code = run(workspace, arguments,
                   target=(target["cdp_endpoint"], runtime_executable(target["runtime_dir"])) if target else None,
                   instance=target.get("instance", "") if target else "",
                   pinned=bool(target.get("shared")) if target else None)
        return code
    finally:
        try:
            finished = {**body, "phase": "active" if code == 0 else "failed"}
            if isinstance(focus, dict):
                finished.update(turn_id=focus["turn"]["id"], lease_id=focus["turn"]["lease_id"])
            post(finished)
            if code != 0:
                write_json_private(receipt, {})
        except DomainError:  # a successful action must not look like one to retry
            print("Browser: activity update unavailable; inspect the page before retrying any action.", file=sys.stderr)


def main(workspace: str, args: list[str] | None = None) -> int:
    arguments = sys.argv[1:] if args is None else args
    if arguments == ["--help"]:
        print("Workspace Chrome control. Use only on explicit owner request.\n"
              "Commands: " + " ".join(sorted(COMMANDS)) + "\n"
              "Use --consumer-id <session inbox UUID> <command>. Configure .qorqut/browser.json; no target is selected "
              "by default.")
        return 0
    try:
        return run_owner(Path(workspace), arguments)
    except (BrowserError, DomainError) as exc:
        print(f"Browser: {exc}", file=sys.stderr)
        return 2
