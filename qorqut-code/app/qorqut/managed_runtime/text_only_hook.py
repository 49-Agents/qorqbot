"""Claude Code runs this file by itself with ``python -I -S``: the standard library is all it may import."""
import json
import os
import sys

NOTE = ('[Picture left out: your model takes no pictures. Work from text; if the job needs the picture itself, tell your manager '
        'that it needs another model.]')


def _worded(value):
    """A tool's result with NOTE for each picture, in the shape that tool answers with."""
    if isinstance(value, list):
        return [_worded(item) for item in value]
    if not isinstance(value, dict):
        return value
    kind, file = value.get("type"), value.get("file")
    if kind in ("image", "document") and ("source" in value or "data" in value):
        return {"type": "text", "text": NOTE}
    if kind == "image" and isinstance(file, dict):
        return {"type": "text", "file": {"filePath": str(file.get("filePath") or ""), "content": NOTE,
                                         "numLines": 1, "startLine": 1, "totalLines": 1}}
    if value.get("isImage") is True:
        return {**value, "stdout": NOTE, "isImage": False}
    # A notebook cell's output keeps its picture under "image", beside the text.
    return {key: _worded(item) for key, item in value.items()
            if key != "image" or not isinstance(item, dict) or "image_data" not in item}


def _reply(hook):
    event, given = hook.get("hook_event_name"), hook.get("tool_response")
    if event == "PreToolUse" and hook.get("tool_name") == "Read":
        path = str((hook.get("tool_input") or {}).get("file_path") or "")
        if path.lower().endswith((".png", ".jpg", ".jpeg", ".gif", ".webp", ".pdf")):
            return {"permissionDecision": "deny",
                    "permissionDecisionReason": f"{os.path.basename(path)} was not read. {NOTE}"}
    if event == "PostToolUse" and (worded := _worded(given)) != given:
        return {"updatedToolOutput": worded}
    return None


if __name__ == "__main__":
    event = json.load(sys.stdin)
    if reply := _reply(event):
        print(json.dumps({"hookSpecificOutput": {"hookEventName": event["hook_event_name"], **reply}}))
