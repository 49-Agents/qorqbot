"""The Claude Code hook of a session whose model takes no pictures (``"pictures": false`` in ``config/session-models.json``).

Such a model refuses a whole request that holds a picture, and the picture stays in the conversation, so every later request
fails too. ``session_models.limited_arguments`` adds this hook to the sessions of these models only. Before a tool runs it refuses
to read a picture or PDF file (a PDF reaches the model as pages, outside the tool's result); after a tool ran it puts a line of
text in the place of every picture in the result. It runs as a file of its own (``python -I -S``), so it uses the standard
library alone.
"""
import json
import os
import sys

FILES = ('.png', '.jpg', '.jpeg', '.gif', '.webp', '.pdf')
NOTE = ('[Picture left out: your model takes no pictures. Work from text; if the job needs the picture itself, tell your manager '
        'that it needs another model.]')


def without_pictures(value):
    """``value`` (a tool's result) with a line of text for each picture, in the shape that tool's result has."""
    if isinstance(value, list):
        return [without_pictures(item) for item in value]
    if not isinstance(value, dict):
        return value
    if value.get('type') in ('image', 'document') and ('source' in value or 'data' in value):      # a content block
        return {'type': 'text', 'text': NOTE}
    if value.get('type') == 'image' and isinstance(value.get('file'), dict):                         # Read
        return {'type': 'text', 'file': {'filePath': str(value['file'].get('filePath') or ''), 'content': NOTE, 'numLines': 1,
                                         'startLine': 1, 'totalLines': 1}}
    if value.get('isImage') is True:                                                                 # Bash printed one
        return {**value, 'stdout': NOTE, 'isImage': False}
    return {key: without_pictures(item) for key, item in value.items()
            if not (key == 'image' and isinstance(item, dict) and 'image_data' in item)}             # a notebook's output


def answer(hook):
    """What the hook replies to one event, or None to leave the call as it is."""
    event = hook.get('hook_event_name')
    if event == 'PreToolUse':
        path = str((hook.get('tool_input') or {}).get('file_path') or '')
        if hook.get('tool_name') == 'Read' and path.lower().endswith(FILES):
            return {'hookEventName': event, 'permissionDecision': 'deny',
                    'permissionDecisionReason': f'{os.path.basename(path)} was not read. {NOTE}'}
    elif event == 'PostToolUse':
        result = hook.get('tool_response')
        cleaned = without_pictures(result)
        if cleaned != result:
            return {'hookEventName': event, 'updatedToolOutput': cleaned}
    return None


if __name__ == '__main__':
    reply = answer(json.load(sys.stdin))
    if reply:
        print(json.dumps({'hookSpecificOutput': reply}))
