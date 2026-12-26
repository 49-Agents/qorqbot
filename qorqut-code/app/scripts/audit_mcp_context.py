"""Read explicitly selected transcript copies; emit sizes/shapes, never source text.

Counts characters, not provider tokens or billing. Codex exec batches are not
attributed to individual operations when the transcript cannot prove the mapping.
No API requests, transcript-store discovery or file writes are performed.
"""

import argparse
from collections import Counter, defaultdict
import hashlib
import json
from pathlib import Path
import re
import statistics

LIMIT = 8 * 1024 * 1024
MCP = "mcp__qorqut__"
RESULT_STATUSES = {"ok", "signoff_required", "accepted", "error"}


def compact(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def text_content(value):
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "\n".join(block.get("text", "") for block in value if isinstance(block, dict))
    return ""


def json_objects(text):
    decode, offset = json.JSONDecoder().raw_decode, 0
    while (start := text.find("{", offset)) >= 0:
        try:
            value, offset = decode(text, start)
        except ValueError:
            offset = start + 1
        else:
            yield value


def is_envelope(value):
    # Slimmed wire envelopes drop request_id on success.
    return (isinstance(value, dict) and value.get("status") in RESULT_STATUSES
            and any(key in value for key in ("request_id", "data", "error", "signoff", "job")))


def _decoded(content):
    try:
        return json.loads(text_content(content))
    except ValueError:
        return None


def envelopes(value):
    """Yields (envelope, wire_chars, was_duplicated_as_text)."""
    if not isinstance(value, dict):
        return
    structured = value.get("structuredContent")
    if isinstance(structured, dict):
        # Decoded even for a non-envelope: a content block whose text is not a string must still raise.
        duplicate = _decoded(value.get("content")) == structured
        if is_envelope(structured):
            yield structured, len(compact(value)), duplicate
        return
    if is_envelope(value):
        yield value, len(compact(value)), False
        return
    if isinstance(value.get("content"), list):
        decoded = _decoded(value["content"])
        if is_envelope(decoded):
            yield decoded, len(compact(value)), False
            return
    for child in value.values():
        for item in child if isinstance(child, list) else [child]:
            if isinstance(item, dict):
                yield from envelopes(item)


def summarize(values):
    ordered, count = sorted(values), len(values)
    return {"count": count, "total_chars": sum(values),
            "median_chars": int(statistics.median(values)) if values else 0,
            "p95_chars": ordered[min(count - 1, int(count * .95))] if values else 0,
            "max_chars": max(values, default=0)}


def read_copy(path, message):
    with path.open("rb") as stream:
        raw = stream.read(LIMIT + 1)
    if len(raw) > LIMIT:
        raise ValueError(message)
    return raw


def jsonl(raw, counts, invalid):
    for line in raw.splitlines():
        try:
            record = json.loads(line)
        except ValueError:
            record = None
        if isinstance(record, dict):
            yield record
        else:
            counts[invalid] += 1


def message_blocks(record):
    message = record.get("message", {})
    content = message.get("content", []) if isinstance(message, dict) else []
    return [block for block in content if isinstance(block, dict)] if isinstance(content, list) else []


def call_grouping(records):
    claude, codex, ungrouped = defaultdict(dict), {}, set()
    for record in records:
        message = record.get("message", {})
        if isinstance(message, dict) and message.get("role") == "assistant":
            for block in message_blocks(record):
                name, identity = block.get("name", ""), block.get("id")
                if block.get("type") != "tool_use" or not isinstance(name, str) or not identity:
                    continue
                if message.get("id"):
                    claude[message["id"]][identity] = name
                elif name.startswith(MCP):
                    ungrouped.add(identity)
        payload = record.get("payload", {})
        if (record.get("type") != "response_item" or not isinstance(payload, dict)
                or payload.get("type") not in {"function_call", "custom_tool_call"} or not payload.get("call_id")):
            continue
        name = payload.get("name", "")
        source = payload.get("input", payload.get("arguments", ""))
        if name.startswith(MCP):
            codex[payload["call_id"]] = ([name], False, False)
        elif name in {"exec", "functions.exec"} and isinstance(source, str):
            names = re.findall(r"tools\.(mcp__qorqut__[a-zA-Z0-9_]+)\s*\(", source)
            if names:
                codex[payload["call_id"]] = (names, "Promise.all" in source,
                                             bool(re.search(r"\bfor\s*\(|\.map\s*\(", source)))
    groups = [[name.removeprefix(MCP) for name in group.values() if name.startswith(MCP)] for group in claude.values()]
    groups = [group for group in groups if group]
    widths = Counter(map(len, groups))
    shapes = Counter(tuple(group) for group in groups if len(group) > 1)
    outer = codex.values()
    return {
        "claude": {"assistant_messages": len(groups), "tool_calls": sum(map(len, groups)),
                   "multi_call_messages": sum(count for width, count in widths.items() if width > 1),
                   "calls_per_message": dict(sorted(widths.items())), "ungrouped_calls": len(ungrouped),
                   "multi_call_shapes": [{"operations": list(shape), "count": count}
                                         for shape, count in shapes.most_common(10)]},
        "codex": {"outer_calls_with_static_mcp_references": len(codex),
                  "multiple_static_references": sum(len(names) > 1 for names, _, _ in outer),
                  "promise_all_markers": sum(parallel for _, parallel, _ in outer),
                  "loop_markers": sum(loop for _, _, loop in outer),
                  "grouping_or_loop_markers": sum(len(names) > 1 or loop for names, _, loop in outer)},
    }


def analyze(path):
    raw = read_copy(path, "Transcript copy exceeds the 8 MiB audit bound")
    calls, seen, records, stamps = {}, set(), [], []
    sizes, canonical = defaultdict(list), defaultdict(list)
    fields, counts = Counter(), Counter()

    def result(identity, body, runtime):
        names = calls.get(identity, [])
        if identity in seen or not any(MCP in name for name in names):
            return
        seen.add(identity)
        text = text_content(body)
        operation = names[0].split(MCP)[-1] if len(names) == 1 else "<exec-batch>"
        sizes[operation].append(len(text))
        counts[runtime + "_result_messages"] += 1
        for value in json_objects(text):
            for envelope, wire_chars, duplicate in envelopes(value):
                size = len(compact(envelope))
                counts["envelopes"] += 1
                counts["duplicated_envelopes"] += duplicate
                counts["envelope_wire_chars"] += wire_chars
                counts["single_copy_envelope_chars"] += size
                canonical[operation].append(size)
                for key, child in envelope.items():
                    if key == "data" and isinstance(child, dict):
                        for subkey, subvalue in child.items():
                            fields[operation + ".data." + subkey] += len(compact(subvalue))
                    else:
                        fields["envelope." + key] += len(compact(child))

    for record in jsonl(raw, counts, "invalid_json_lines"):
        records.append(record)
        if record.get("timestamp"):
            stamps.append(record["timestamp"])
        if record.get("type") == "response_item":
            payload = record.get("payload", {})
            kind, identity = payload.get("type"), payload.get("call_id")
            if kind in {"function_call", "custom_tool_call"}:
                name = payload.get("name", "")
                calls[identity] = ([name] if MCP in name else
                                   re.findall(r"tools\.([a-zA-Z0-9_]+)", payload.get("input", payload.get("arguments", ""))))
            elif kind in {"function_call_output", "custom_tool_call_output"}:
                result(identity, payload.get("output"), "codex")
        for block in message_blocks(record):
            if block.get("type") == "tool_use":
                calls[block["id"]] = [block["name"]]
            elif block.get("type") == "tool_result":
                result(block.get("tool_use_id"), block.get("content"), "claude")
        if record.get("type") == "system" and record.get("hookAdditionalContext"):
            # Hook logs may repeat delivered content, so they are not counted as MCP.
            counts["logged_hook_context_chars"] += len(text_content(record["hookAdditionalContext"]))
    return {"file": str(path), "sha256": hashlib.sha256(raw).hexdigest(), "bytes": len(raw),
            "first_timestamp": stamps[0] if stamps else None, "last_timestamp": stamps[-1] if stamps else None,
            "counts": dict(counts),
            "results": {key: summarize(value) for key, value in sorted(sizes.items())},
            "canonical_envelopes": {key: summarize(value) for key, value in sorted(canonical.items())},
            "field_chars": dict(fields.most_common(25)), "call_grouping": call_grouping(records)}


def symlinked(path):
    return any(part.is_symlink() for part in (path, *path.parents))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("paths", nargs="+", type=Path, help="Explicit files or project-owned sessions directories")
    parser.add_argument("--latest-per-directory", type=int, default=6)
    args = parser.parse_args()
    if not 1 <= args.latest_per_directory <= 20:
        parser.error("latest-per-directory must be between 1 and 20")
    files = set()
    for path in args.paths:
        if symlinked(path):
            parser.error("Transcript input cannot follow symlinks")
        if path.is_dir():
            latest = sorted(path.glob("*.jsonl"), key=lambda item: (item.stat().st_mtime, item.name), reverse=True)
            files.update(latest[:args.latest_per_directory])
        else:
            files.add(path)
    reports = []
    for path in sorted(files):
        if path.is_symlink() or not path.is_file() or path.suffix != ".jsonl" or path.stat().st_size > LIMIT:
            parser.error("Expected a regular transcript copy no larger than 8 MiB")
        reports.append(analyze(path))
    print(json.dumps({"measurement": "characters, not provider tokens; logged copies are not proof of model-visible context",
                      "sessions": reports}, indent=2))


if __name__ == "__main__":
    main()
