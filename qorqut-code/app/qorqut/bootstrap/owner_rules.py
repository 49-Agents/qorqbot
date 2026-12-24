"""Bound the owner-rule notice to the available hook context and validate delivered-rule records."""

from contextlib import contextmanager
import json
import re


# A projected skill name: the cleanup skill, a native role skill (packages.py ID), or a plugin/extension skill
# (the agentic layer's ID_PATTERN in util.py, which digits, dots and underscores are part of).
NAME = re.compile(r'qorqut-(?:cleanup|role-[a-z][a-z0-9-]{0,63}|plugin-[a-z0-9][a-z0-9._-]{0,63})')
HASH = re.compile(r'sha256:[0-9a-f]{64}')
RECORD_BYTES = 8 * 1024 * 1024


def valid_rules(value):
    """The valid projected name to rule hash entries of an untrusted mapping, or None when it is not a mapping."""
    if not isinstance(value, dict):
        return None
    return {name: digest for name, digest in value.items()
            if isinstance(name, str) and isinstance(digest, str) and NAME.fullmatch(name) and HASH.fullmatch(digest)}


class Record(dict):
    """This conversation's validated rules, with whether a usable record was found and whether it must be rewritten."""

    def __init__(self):
        super().__init__(rules={})
        self.present = False
        self.damaged = False


@contextmanager
def delivery_record(path):
    """Lock this conversation's record and yield its validated ``{'rules': {name: hash}}``.

    An unparseable, wrongly shaped, oversized or badly encoded file reads as no record, and an invalid entry
    is dropped; either marks the record damaged for a clean rewrite after a successful output. An unsafe path
    or symlink is refused: nothing is read or repaired through it."""
    from .activity_hook import activity_lock, private_folder, safe_path
    if not safe_path(path.parent):
        raise ValueError('unsafe directory')
    private_folder(path.parent)
    with activity_lock(path):
        if not safe_path(path):
            raise ValueError('unsafe record')
        value = Record()
        if path.exists():
            try:
                with path.open('rb') as stream:
                    raw = stream.read(RECORD_BYTES + 1)
                if len(raw) > RECORD_BYTES:
                    raise ValueError('record too large')
                content = json.loads(raw.decode('utf-8'))
                if isinstance(content, dict) and set(content) == {'rules'} and isinstance(content['rules'], dict):
                    rules = valid_rules(content['rules'])
                    value['rules'] = rules
                    value.present = True
                    value.damaged = len(rules) != len(content['rules'])
                else:
                    value.damaged = True
            except (OSError, ValueError, TypeError, RecursionError):
                value.damaged = True
        yield value


def notice(names, *, start, limit=400):
    """One bounded line naming the skills. The always-loaded skills come first: their start text carries no owner rule,
    so a name cut off as ``+N more`` would leave that rule unread. Without room for one name there is no line, and the
    next prompt tells it."""
    from qorqut_agentic.behavior.instructions import ALWAYS_SKILLS
    names = sorted(names, key=lambda name: (name not in ALWAYS_SKILLS, name))
    if not names:
        return ''
    prefix = 'Owner rules apply in these skills: ' if start else 'Owner rules changed in: '
    suffix = '. Open the skill before working in its area.' if start else '. Open that skill again before acting in its area.'
    limit = min(400, limit)
    for count in range(len(names), 0, -1):
        listed = names[:count]
        if count < len(names):
            listed = [*listed, f'+{len(names) - count} more']
        line = prefix + ', '.join(listed) + suffix
        if len(line) <= limit:
            return line
    return ''
