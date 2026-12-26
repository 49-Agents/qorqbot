"""Standard library only; malformed or unknown transcript records are skipped, never raised on."""
from itertools import groupby
import json
import re
import shlex

ARG_LIMIT = 160
ERROR_LIMIT = 300
SIGNATURE_LIMIT = 120
SETUP_TOOL = "extensions_setup"

_SECRETS = (
    (r"(?i)\b(?:sk-|fmu\d-|ghp_|gho_|xox[baprs]-|xapp-)[A-Za-z0-9_-]{12,}", "[REDACTED]"),
    (r"(?i)Bearer\s+[A-Za-z0-9._-]{16,}", "[REDACTED]"),
    # A Google client secret, and the one-time code in the address Google's consent page returns to.
    (r"\bGOCSPX-[A-Za-z0-9_-]{10,}", "[REDACTED]"),
    (r"(?i)([?&]code=)[^&\s\"']+", r"\1[REDACTED]"),
    (r"""(?i)((?:password|passwd|secret|token|api[_-]?key)["']?\s*[=:]\s*)(?:"[^"]*"|'[^']*'|\S+)""", r"\1[REDACTED]"),
)

_TOOL_OPERATIONS = {tool: operation for operation, tools in (
    ("read", "Read NotebookRead"), ("search", "Grep WebSearch ToolSearch"), ("list", "Glob LS"), ("write", "Write"),
    ("edit", "Edit MultiEdit NotebookEdit apply_patch"), ("execute", "Bash shell local_shell exec_command"),
    ("web_fetch", "WebFetch")) for tool in tools.split()}
_WORD_OPERATIONS = {word: operation for operation, words in (
    ("list", "list"), ("read", "get read view open"), ("search", "search find query grep"),
    ("write", "create write save put submit send add"), ("edit", "update edit patch replace modify set delete remove"),
    ("execute", "exec execute run shell bash"), ("web_fetch", "fetch http browse")) for word in words.split()}

_SUBCOMMAND_TOOLS = {"git", "npm", "pnpm", "yarn", "pip", "pip3", "cargo", "docker", "kubectl", "go", "uv", "gh"}
_PATH_KEYS = {"Read": "file_path", "Edit": "file_path", "Write": "file_path", "MultiEdit": "file_path",
              "NotebookEdit": "notebook_path"}
# Retired tools stay listed: older transcripts still hold their calls.
_PRIVATE = {"personal_set", "personal_get", "owner_directive_capture", "owner_directives_list", "instruction_progress_get",
            "instruction_receipt_record"}

_VOLATILE = (
    (r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?", "<time>"),
    (r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b", "<id>"),
    (r"\"[^\"]*\"|`[^`]*`|(?<!\w)'[^']*'", "<str>"),
    (r"(?<![\w:/.])/[\w.\-~@+]+(?:/[\w.\-~@+]*)*", "<path>"),
    (r"\b(?=[0-9a-fA-F]*\d)[0-9a-fA-F]{8,}\b", "<id>"),
    (r"\d+", "<n>"),
)


def _text(value):
    return value if isinstance(value, str) else ""


def _squash(text):
    return re.sub(r"\s+", " ", text).strip()


def _clean(text, limit):
    text = _squash(text)
    for pattern, replacement in _SECRETS:
        text = re.sub(pattern, replacement, text)
    return text[:limit]


def _short_name(tool):
    return re.split(r"__|\.", tool)[-1]


def _private(tool):
    return _short_name(tool) in _PRIVATE


def _operation(tool):
    if tool in _TOOL_OPERATIONS:
        return _TOOL_OPERATIONS[tool]
    spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", _short_name(tool))
    words = (word.lower() for word in re.split(r"[\s_\-]+", spaced))
    return next((_WORD_OPERATIONS[word] for word in words if word in _WORD_OPERATIONS), "other")


def _command(given):
    if isinstance(given, str):
        return given
    if isinstance(given, dict):
        for key in ("command", "cmd"):
            value = given.get(key)
            if isinstance(value, str):
                return value
            if isinstance(value, list) and all(isinstance(part, str) for part in value):
                return shlex.join(value)
    return None


def _shell_shape(command):
    if not command.strip():
        return "execute:?"
    if any(mark in command for mark in (";", "&&", "|", "`", "$(")):
        found = re.match(r"\s*(?:[A-Za-z_]\w*=\S*\s+)*([^\s;&|`$()<>]+)", command)
        return f"execute:{found[1]}+" if found else "execute:?"
    try:
        words = shlex.split(command)
    except ValueError:
        return "execute:?"
    while words and re.fullmatch(r"[A-Za-z_]\w*=.*", words[0]):
        words.pop(0)
    if not words:
        return "execute:?"
    if words[0] in _SUBCOMMAND_TOOLS:
        sub = next((word for word in words[1:] if not word.startswith("-")), None)
        if sub:
            return f"execute:{words[0]} {sub}"
    return f"execute:{words[0]}"


def _shape(operation, given, command):
    if operation == "execute":
        if command is not None:
            return _shell_shape(command)
        if isinstance(given, dict) and not given:
            return "execute:?"
    keys = sorted(str(key) for key in given)[:12] if isinstance(given, dict) else []
    return f"{operation}:{','.join(keys)}"


def _compact(given):
    try:
        return json.dumps(given, sort_keys=True, separators=(",", ":"), default=str, ensure_ascii=False)
    except (TypeError, ValueError):
        return str(given)


def _digest(tool, given, command):
    if _private(tool):
        return "not shown"
    if _short_name(tool) == SETUP_TOOL:
        # A value handed in for an extension's set-up never reaches a digest: field ids only.
        if not isinstance(given, dict):
            return "not shown"
        if "values" in given:
            values = given["values"]
            given = {**given, "values": sorted(values) if isinstance(values, dict) else "not shown"}
        return _clean(_compact(given), ARG_LIMIT)
    value = command
    if value is None and isinstance(given, dict):
        if tool in _PATH_KEYS:
            value = _text(given.get(_PATH_KEYS[tool])) or _text(given.get("path"))
        elif tool in ("Grep", "Glob"):
            value = " ".join(part for part in (_text(given.get("pattern")), _text(given.get("path"))) if part)
        elif tool in ("Agent", "Task"):
            value = _text(given.get("description"))
    if not value:
        value = given if isinstance(given, str) else _compact(given)
    return _clean(value, ARG_LIMIT)


def _add_call(found, tool, given, record, segment, sidechain):
    operation = _operation(tool)
    command = _command(given) if operation == "execute" else None
    at = record.get("timestamp")
    call = {"index": len(found), "at": at if isinstance(at, str) else None, "tool": tool, "operation": operation,
            "shape": "private" if _private(tool) else _shape(operation, given, command),
            "arg": _digest(tool, given, command), "ok": None, "error": None, "interrupted": False,
            "segment": segment, "sidechain": sidechain}
    found.append(call)
    return call


def _flatten(content):
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    parts = (item.get("text") if isinstance(item, dict) else item for item in content)
    return "\n".join(part for part in parts if isinstance(part, str))


def _finish(call, failed, error, interrupted=False):
    if call["ok"] is not None:
        return
    call["ok"] = not failed
    call["interrupted"] = bool(interrupted)
    if _private(call["tool"]):
        error = "private operation failed"
    call["error"] = (_clean(error or "", ERROR_LIMIT) or "failed") if failed else None


def _claude(records):
    found, by_id, segment = [], {}, 0
    for record in records:
        if not isinstance(record, dict):
            continue
        message = record.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        kind, side = record.get("type"), record.get("isSidechain") is True
        blocks = [block for block in content if isinstance(block, dict)] if isinstance(content, list) else []
        if kind == "assistant":
            for block in blocks:
                if block.get("type") == "tool_use" and isinstance(block.get("name"), str):
                    call = _add_call(found, block["name"], block.get("input"), record, segment, side)
                    if isinstance(block.get("id"), str):
                        by_id[block["id"]] = call
        elif kind == "user":
            results = [block for block in blocks if block.get("type") == "tool_result"]
            if not results:
                if isinstance(content, (str, list)) and record.get("isMeta") is not True and not side:
                    segment += 1
                continue
            extra = record.get("toolUseResult")
            info = extra if isinstance(extra, dict) and len(results) == 1 else {}
            interrupted = info.get("interrupted") is True
            for block in results:
                call = by_id.get(block.get("tool_use_id"))
                if call is None:
                    continue
                failed = block.get("is_error") is True or interrupted
                error = _flatten(block.get("content"))
                if failed and not error.strip():
                    error = _text(info.get("stderr")) or _text(extra)
                    if not error.strip() and interrupted:
                        error = "interrupted"
                _finish(call, failed, error, interrupted)
    return found


def _codex_output(output):
    if isinstance(output, dict):
        meta = output.get("metadata")
        failed = output.get("success") is False or (
            isinstance(meta, dict) and isinstance(meta.get("exit_code"), int) and meta["exit_code"] != 0)
        return failed, _flatten(output.get("content")) or _text(output.get("output"))
    if not isinstance(output, str):
        return False, ""
    try:
        data = json.loads(output)
    except ValueError:
        data = None
    if not isinstance(data, dict):
        return False, output
    meta = data.get("metadata")
    code = meta.get("exit_code") if isinstance(meta, dict) else None
    failed = isinstance(code, int) and not isinstance(code, bool) and code != 0
    text = data["output"] if isinstance(data.get("output"), str) else output
    return failed or data.get("success") is False, text


def _codex(records):
    found, by_id, segment = [], {}, 0
    for record in records:
        payload = record.get("payload") if isinstance(record, dict) else None
        if not isinstance(payload, dict):
            continue
        outer, kind = record.get("type"), payload.get("type")
        if outer == "event_msg":
            item = payload.get("item")
            if kind == "user_message" or (
                    kind == "item_completed" and isinstance(item, dict) and item.get("type") == "UserMessage"):
                segment += 1
        elif outer != "response_item":
            continue
        elif kind in ("function_call", "custom_tool_call", "local_shell_call"):
            if kind == "local_shell_call":
                action = payload.get("action")
                name = "local_shell"
                given = {"command": action.get("command")} if isinstance(action, dict) else {}
            else:
                name = payload.get("name")
                given = payload.get("arguments" if kind == "function_call" else "input")
                if isinstance(given, str):
                    try:
                        given = json.loads(given)
                    except ValueError:
                        pass
            if not isinstance(name, str):
                continue
            call = _add_call(found, name, given, record, segment, False)
            identity = payload.get("call_id", payload.get("id"))
            if isinstance(identity, str):
                by_id[identity] = call
        elif kind in ("function_call_output", "custom_tool_call_output"):
            call = by_id.get(payload.get("call_id"))
            if call is not None:
                _finish(call, *_codex_output(payload.get("output")))
    return found


def calls(records, *, provider="claude"):
    """``records`` may be any iterable of decoded records and is read once."""
    if records is None or isinstance(records, (str, bytes, dict)):
        return []
    try:
        records = iter(records)
    except TypeError:
        return []
    return (_codex if provider == "codex" else _claude)(records)


def problems(found):
    out, position = [], 0
    for (failed, tool, segment), run in groupby(found, lambda c: (c["ok"] is False, c["tool"], c["segment"])):
        run = list(run)
        for index, call in enumerate(run, position):
            if not failed:
                break
            following = found[index + 1] if index + 1 < len(found) else None
            out.append({
                "index": call["index"], "at": call["at"], "tool": tool, "arg": call["arg"], "error": call["error"],
                "interrupted": call["interrupted"],
                "retried": bool(following and following["segment"] == segment and following["tool"] == tool),
                "recovered": any(later["segment"] == segment and later["tool"] == tool and later["ok"] is True
                                 for later in found[index + 1:]),
                "streak": len(run),
            })
        position += len(run)
    return out


def error_signature(tool, error):
    text = _squash(error or "")
    for pattern, placeholder in _VOLATILE:
        text = re.sub(pattern, placeholder, text)
    return f"{tool}: {text}".lower()[:SIGNATURE_LIMIT]


def group_problems(sessions):
    groups = {}
    for session in sessions:
        for item in session.get("problems") or []:
            signature = error_signature(item["tool"], item["error"])
            groups.setdefault(signature, []).append((session.get("agent"), session.get("key"), item))
    out = []
    for signature, found in groups.items():
        stamps = [item["at"] for _, _, item in found if item.get("at")]
        out.append({
            "signature": signature, "tool": found[0][2]["tool"], "count": len(found),
            "agents": sorted({agent for agent, _, _ in found if isinstance(agent, str)}),
            "sessions": len({(agent, key) for agent, key, _ in found}),
            "first_at": min(stamps, default=None), "last_at": max(stamps, default=None),
            "recovered": sum(bool(item.get("recovered")) for _, _, item in found),
            "examples": [{"agent": agent, "session": key, "at": item.get("at"), "arg": item.get("arg"),
                          "error": item.get("error")} for agent, key, item in found[:3]],
        })
    return sorted(out, key=lambda group: (-group["count"], group["signature"]))


def repeats(found, *, minimum=3):
    out = []
    for (tool, arg, _), run in groupby(found, lambda c: (c["tool"], c["arg"], c["segment"])):
        run = list(run)
        # Redacted arguments deliberately carry no equality information.
        if len(run) >= minimum and not _private(tool):
            out.append({"tool": tool, "arg": arg, "count": len(run), "first_index": run[0]["index"], "at": run[0]["at"],
                        "failed": sum(call["ok"] is False for call in run)})
    return out


def _sequences(sessions, field, shortest, longest):
    """``{sequence: [occurrences, sessions, agents, examples]}``, counting no occurrence that overlaps the one before."""
    stats = {}
    for number, session in enumerate(sessions):
        agent = session.get("agent")
        for _, block in groupby(session.get("calls") or [], lambda c: (c["segment"], c["sidechain"])):
            block = list(block)
            tokens = tuple(call[field] for call in block)
            ends = {}
            for start in range(len(tokens)):
                for end in range(start + shortest, min(start + longest, len(tokens)) + 1):
                    sequence = tokens[start:end]
                    if ends.get(sequence, 0) > start:
                        continue
                    ends[sequence] = end
                    stat = stats.get(sequence) or stats.setdefault(sequence, [0, set(), set(), []])
                    stat[0] += 1
                    stat[1].add(number)
                    stat[2].add(agent)
                    if len(stat[3]) < 3:
                        stat[3].append({"agent": agent, "session": session.get("key"), "at": block[start]["at"],
                                        "args": [call["arg"] for call in block[start:end]]})
    return stats


def patterns(sessions, *, min_length=2, max_length=5, min_occurrences=3, limit=50):
    out = []
    for projection in ("tool", "shape"):
        stats = _sequences(sessions, projection, max(min_length, 2), max_length)
        kept = {s: stat for s, stat in stats.items() if stat[0] >= min_occurrences and len(set(s)) > 1}
        # A part of a longer sequence that occurs no more often than the whole says nothing of its own.
        dominated = {sequence[start:start + length]
                     for sequence, stat in kept.items()
                     for length in range(min_length, len(sequence))
                     for start in range(len(sequence) - length + 1)
                     if kept.get(sequence[start:start + length], (None,))[0] == stat[0]}
        out += [{"projection": projection, "sequence": list(sequence), "length": len(sequence), "occurrences": count,
                 "sessions": len(numbers), "agents": sorted(a for a in agents if isinstance(a, str)), "examples": examples}
                for sequence, (count, numbers, agents, examples) in kept.items() if sequence not in dominated]
    out.sort(key=lambda p: (-p["occurrences"] * p["length"], -p["length"], p["sequence"], p["projection"]))
    return out[:limit]
