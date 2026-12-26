import re

from qorqut.transcript_provenance import is_compaction

_AUTOMATIC = ("Inbox watcher ", "Your inbox has pending updates.",
              "This session was superseded by a newer session for the same agent.", "<in-app-browser-context ")
_TOKEN = re.compile(r"\b(?:fmu\d-|sk-)[A-Za-z0-9_-]{16,}")


def _joined(message, kind):
    return "\n".join(block.get("text", "") for block in message.get("content", []) if block.get("type") == kind)


def _owner_item(row):
    payload = row.get("payload")
    if row.get("type") == "event_msg" and isinstance(payload, dict) and payload.get("type") == "item_completed":
        item = payload.get("item") or {}
        return item if item.get("type") == "UserMessage" else None


def messages(records):
    """Adapts saved Codex events to transcript rows.

    Only explicit user events are the owner speaking: user-role response items also hold injected text and replays."""
    modern = any(_owner_item(row) and not is_compaction(row) for row in records)
    seen = set()
    for index, row in enumerate(records):
        stamp, payload = row.get("timestamp"), row.get("payload")
        if is_compaction(row):
            # A boundary even without text, or what follows would be read as answering the last owner message.
            yield {"type": "summary", "timestamp": stamp}
            continue
        if not isinstance(payload, dict):
            continue
        role, identity, content = "user", None, None
        if row.get("type") == "event_msg":
            if modern:
                if item := _owner_item(row):
                    identity, content = item.get("id"), _joined(item, "text")
            elif payload.get("type") == "user_message":
                content = payload.get("message")
            if isinstance(content, str) and content.lstrip().startswith(_AUTOMATIC):
                content = ""  # stays as a boundary: its reply does not answer the owner
        elif (row.get("type"), payload.get("type"), payload.get("role")) == ("response_item", "message", "assistant"):
            role, identity, content = "assistant", payload.get("id"), _joined(payload, "output_text")
        if not isinstance(content, str) or identity and identity in seen:
            continue
        seen.add(identity)
        yield {"type": role, "uuid": identity or f"codex-{index}", "timestamp": stamp,
               "origin": {"kind": "human" if content else "system"},
               "message": {"content": _TOKEN.sub("[REDACTED CREDENTIAL]", content)}}
