"""Segment i of a session file runs from compaction boundary i to i+1. Reads only."""
from dataclasses import dataclass, field
import json
from pathlib import Path
import re

MIN_BYTES = 200_000
NOT_OWNER = ("<qorqut-system-input", "Another Claude session", "[Your previous response", "This session is being continued",
             "<command-", "<local-command", "Caveat:", "<task-notification", "<system-reminder", "[Request interrupted")
RESULT_CAPS = (2000, 800, 300, 120)
_PASTED = re.compile(r"</?pasted_content[^>]*>")
_NOTICE = re.compile(r'<qorqut-system-input[^>]*type="([^"]+)"')
_CARD = re.compile(r"\b(?:\d[ -]?){13,19}\b")
_SECRET = re.compile(r"(?i)\b(password|passwd|pwd|passcode|cvv|cvc)\b(\s*(?:is|:|=|-)?\s*)\S+")
_LABELS = {"owner": "OWNER", "notice": "SYSTEM NOTICE", "agent": "YOU", "call": "TOOL CALL", "result": "TOOL RESULT"}


def scrub(text):
    return _SECRET.sub(r"\1\2[removed]", _CARD.sub("[number removed]", text))


@dataclass
class Segment:
    index: int
    started: str = ""
    ended: str = ""
    events: list = field(default_factory=list)      # (kind, text, record id): owner, notice, agent, call, result
    kept: list = field(default_factory=list)        # events the native compactor carried over verbatim
    owner: list = field(default_factory=list)       # {"id", "at", "text", "reply"}
    summary_after: str | None = None
    pre_tokens: int | None = None


def text_of(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(part.get("text", "") for part in content if isinstance(part, dict) and part.get("type") == "text")
    return ""


def _owner(text):
    text = scrub(_PASTED.sub("", text or "").strip())
    if text and not any(mark in text[:400] for mark in NOT_OWNER):
        yield "owner", text


def _events(record):
    kind = record.get("type")
    if kind == "attachment":
        attachment = record.get("attachment") or {}
        if attachment.get("type") != "queued_command":
            return
        prompt = attachment.get("prompt")
        prompt = prompt if isinstance(prompt, str) else text_of(prompt)
        if (attachment.get("origin") or {}).get("kind") == "human":
            yield from _owner(prompt)
        elif notice := _NOTICE.search(prompt or ""):
            yield "notice", notice.group(1)
    elif kind == "user" and not record.get("isMeta"):
        content = record["message"].get("content")
        results = [part for part in content if isinstance(part, dict) and part.get("type") == "tool_result"] \
            if isinstance(content, list) else []
        for part in results:
            body = part.get("content")
            body = body if isinstance(body, str) else json.dumps(body, ensure_ascii=False)
            if '"type": "image"' in body or '"type":"image"' in body:
                body = "[image]"
            yield "result", ("ERROR " if part.get("is_error") else "") + scrub(body)
        if results:
            return
        raw = text_of(content)
        if notice := _NOTICE.search(raw[:600]):
            yield "notice", notice.group(1)
        else:
            yield from _owner(raw)
    elif kind == "assistant":
        for part in record["message"].get("content") or []:
            if not isinstance(part, dict):
                continue
            if part.get("type") == "text" and part["text"].strip():
                yield "agent", scrub(part["text"].strip())
            elif part.get("type") == "tool_use":
                call = scrub(json.dumps(part.get("input"), ensure_ascii=False))[:300]
                yield "call", f"{part['name']} {call}"


def agent_names(agents_root):
    names = {}
    for profile in Path(agents_root).glob("*/agent.yaml"):
        for line in profile.read_text().splitlines():
            if line.startswith("name:"):
                names[profile.parent.name] = line.split(":", 1)[1].strip()
    return names


def session_files(claude_projects_root):
    return sorted(path for path in Path(claude_projects_root).glob("*-operations-agents-*/*.jsonl")
                  if path.stat().st_size >= MIN_BYTES)


def segments(path):
    result, seen, waiting = [Segment(0)], set(), None
    for line in open(path, errors="replace"):
        try:
            record = json.loads(line)
        except ValueError:
            continue
        current, stamp = result[-1], record.get("timestamp") or ""
        if stamp:
            current.started = current.started or stamp
            current.ended = stamp
        if record.get("type") == "system" and record.get("subtype") == "compact_boundary":
            details = record.get("compactMetadata") or {}
            carried = set((details.get("preservedMessages") or {}).get("uuids") or [])
            current.kept = [event for event in current.events if event[2] in carried]
            result.append(Segment(current.index + 1, pre_tokens=details.get("preTokens")))
        elif record.get("isCompactSummary"):
            if len(result) > 1:
                result[-2].summary_after = scrub(text_of(record["message"].get("content")))
        else:
            for kind, text in _events(record):
                if kind == "owner":
                    if text[:200] in seen:
                        continue
                    seen.add(text[:200])
                    waiting = {"id": f"o{len(seen)}", "at": stamp[:16], "text": text, "reply": ""}
                    current.owner.append(waiting)
                    text = f"[{waiting['id']} {waiting['at']}] {text}"
                elif kind == "agent" and waiting is not None and not waiting["reply"]:
                    waiting["reply"] = text[:300]
                current.events.append((kind, text, record.get("uuid")))
    return result


def render(segment, budget=300_000, kept=False):
    for cap in RESULT_CAPS:
        lines, notices = [], 0
        for kind, text, _ in (segment.kept if kept else segment.events):
            if kind == "notice":
                notices += 1
                continue
            if notices:
                lines.append(f"[{notices} system notices]")
                notices = 0
            if kind == "result" and len(text) > cap:
                text = text[:cap] + f" …[{len(text) - cap} more characters]"
            if kind == "agent" and len(text) > 4 * cap:
                text = text[:4 * cap] + " …"
            lines.append(f"{_LABELS[kind]}: {text}")
        rendered = "\n".join(lines)
        if len(rendered) <= budget:
            return rendered
    return rendered[:budget // 2] + "\n…[middle of the conversation left out]…\n" + rendered[-budget // 2:]
