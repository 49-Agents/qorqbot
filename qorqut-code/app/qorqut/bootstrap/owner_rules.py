"""What a running conversation is told of the owner's preferences (the general ones, and those for single skills), and the
validated record of what each conversation was given."""

from contextlib import contextmanager
import hashlib
import json
import re

# A projected skill: the cleanup skill, a native role skill, or a plugin/extension skill.
NAME = re.compile(r"qorqut-(?:cleanup|role-[a-z][a-z0-9-]{0,63}|plugin-[a-z0-9][a-z0-9._-]{0,63})")
HASH = re.compile(r"sha256:[0-9a-f]{64}")
RECORD_BYTES = 8 * 1024 * 1024
PREFERENCES_TEXT_LIMIT = 3000  # a hook shows longer general preferences only as the way to read them
# The provenance line agents/context.py writes above the general preferences of a start file.
START_PREFERENCES = re.compile(
    r"^\[source=user-preferences/preferences; (?:revision=[^;\]\n]*; )?hash=(sha256:[0-9a-f]{64})\]$", re.MULTILINE)
START_FILE_BYTES = 1024 * 1024


def _is_hash(value):
    return isinstance(value, str) and HASH.fullmatch(value) is not None


def valid_rules(value):
    """The valid ``{skill name: rule hash}`` entries of an untrusted mapping; None when it is no mapping."""
    if not isinstance(value, dict):
        return None
    return {name: digest for name, digest in value.items()
            if isinstance(name, str) and NAME.fullmatch(name) and _is_hash(digest)}


def valid_preferences(value):
    """``(hash, text or None)`` of the general preferences an untrusted mapping names, or None when it names none."""
    if not isinstance(value, dict) or not _is_hash(value.get("hash")):
        return None
    text = value.get("text")
    return value["hash"], text if isinstance(text, str) else None


def preferences_hash(text):
    """The hash that names one text of the general preferences."""
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


def start_file_preferences(folder):
    """The hash of the general preferences the folder's start file holds, or None when that cannot be told."""
    path = folder / "AGENTS.md"
    try:
        if path.is_symlink():
            return None
        with path.open("rb") as stream:
            found = START_PREFERENCES.search(stream.read(START_FILE_BYTES).decode("utf-8", "replace"))
    except OSError:
        return None
    return found.group(1) if found else None


def held_preferences(folder, told, current, *, at_start, resumed=False, codex_compaction=False):
    """The hash of the general preferences a conversation holds as this event finds it.

    ``told`` is what its record says it was given. A start loads the start file anew, and a clear or compaction drops
    what a hook said before; a resumed conversation still has that too. After a compaction Codex builds from the
    instructions loaded when the conversation opened (``codex_compaction``), so nothing tells what it holds."""
    if codex_compaction:
        return None
    if at_start:
        return current if resumed and told == current else start_file_preferences(folder)
    return told if told is not None else start_file_preferences(folder)


class Record(dict):
    present = damaged = False  # a usable record was found; it needs a rewrite


@contextmanager
def delivery_record(path):
    """Lock and yield this conversation's ``{'rules': {name: hash}, 'preferences': hash}``, the second only when general
    preferences were recorded. An unreadable file yields no rules and is marked damaged, an unsafe path raises."""
    from .activity_hook import activity_lock, private_folder, safe_path
    if not safe_path(path.parent):
        raise ValueError("unsafe directory")
    private_folder(path.parent)
    with activity_lock(path):
        if not safe_path(path):
            raise ValueError("unsafe record")
        record = Record(rules={})
        if path.exists():
            try:
                with path.open("rb") as stream:
                    raw = stream.read(RECORD_BYTES + 1)
                if len(raw) > RECORD_BYTES:
                    raise ValueError("record too large")
                content = json.loads(raw.decode("utf-8"))
                stored = (content["rules"] if isinstance(content, dict) and set(content) - {"preferences"} == {"rules"}
                          else None)
                if (rules := valid_rules(stored)) is None:
                    record.damaged = True
                else:
                    record["rules"] = rules
                    record.present = True
                    record.damaged = len(rules) != len(stored)
                    if _is_hash(content.get("preferences")):
                        record["preferences"] = content["preferences"]
                    elif "preferences" in content:
                        record.damaged = True
            except (OSError, ValueError, TypeError, RecursionError):
                record.damaged = True
        yield record


def notice(names, *, start, limit=400):
    """One line naming the skills within ``min(400, limit)`` characters, or ''. Always-loaded skills come first: their
    start text carries no preference, so cutting one off would leave that one unread."""
    from qorqut_agentic.behavior.instructions import ALWAYS_SKILLS
    names = sorted(names, key=lambda name: (name not in ALWAYS_SKILLS, name))
    prefix, suffix = (
        ("Preferences apply in these skills: ", ". Open the skill before working in its area.") if start
        else ("Preferences changed in: ", ". Open that skill again before acting in its area."))
    for count in range(len(names), 0, -1):
        more = [f"+{len(names) - count} more"] if count < len(names) else []
        line = prefix + ", ".join(names[:count] + more) + suffix
        if len(line) <= min(400, limit):
            return line
    return ""


def _whole_text(path):
    """A managed file's whole text with its line ends as written; None for a link, an oversized or an unreadable file."""
    from .client import path_has_symlink
    try:
        if path_has_symlink(path) or not path.is_file():
            return None
        with path.open("rb") as stream:
            raw = stream.read(START_FILE_BYTES + 1)
        return raw.decode("utf-8") if len(raw) <= START_FILE_BYTES else None
    except (OSError, UnicodeError):
        return None


def _prepared_skill(start_file, name):
    """The text the start file holds in full for the skill ``name``, or None when it does not hold it exactly once."""
    opened = list(re.finditer(rf'^<skill name="{re.escape(name)}" path="[^"\n]*">\n', start_file, re.MULTILINE))
    if len(opened) != 1:
        return None
    begin = opened[0].end()
    following = start_file.find('\n<skill name="', begin)
    end = start_file.rfind("\n</skill>", begin, len(start_file) if following < 0 else following)
    return start_file[begin:end] if end >= 0 else None


def preference_block(workspace, start_file, name, digest):
    """The preferences of the skill ``name`` as a block of their own, or None when they cannot be proved complete: the
    start file holds the skill's own text, the installed skill is exactly that text followed by inserted preferences, and
    those are the ones ``digest`` names."""
    from qorqut.agentic.skill_rules import PREFIX, split_inserted
    own = _prepared_skill(start_file, name)
    installed = _whole_text(workspace / ".claude/skills" / name / "SKILL.md")
    found = split_inserted(installed, own) if own is not None and installed is not None else None
    if found is None:
        return None
    key, preferences = found
    # The hash names the rule file's bytes; insertion trims them, and a file commonly ends with one newline.
    if digest not in (preferences_hash(preferences), preferences_hash(preferences + "\n")):
        return None
    return (f"## Complete preferences for {name}\nFrom user-preferences/{PREFIX}{key}.md\n"
            "Replace this skill's earlier preferences. Keep every required step, permission and Signoff in the skill. "
            "If a preference conflicts with a step, ask the owner.\n\n"
            f"{preferences}\n\nEnd of preferences for {name}.")


def with_preference_blocks(workspace, names, rules, *, start, line, rest, limit):
    """The notice of a conversation's start: ``line``, or, for those of ``names`` whose own text the start file already
    holds, their preferences in blocks of their own, so that these skills need not be opened again. A block is given only
    whole: with ``rest``, which follows the notice, everything stays within ``limit``; else the skill stays in the line."""
    from qorqut_agentic.behavior.instructions import ALWAYS_SKILLS
    held = [name for name in ALWAYS_SKILLS if name in names and name in rules]
    start_file = _whole_text(workspace / "AGENTS.md") if held else None
    if start_file is None:
        return line
    others, blocks = list(names), []
    for name in held:
        block = preference_block(workspace, start_file, name, rules[name])
        if block is None:
            continue
        remaining = [other for other in others if other != name]
        shorter = notice(remaining, start=start)
        candidate = "\n\n".join(filter(None, (shorter, *blocks, block)))
        if (shorter or not remaining) and len("\n\n".join(filter(None, (candidate, rest)))) <= limit:
            others, blocks, line = remaining, [*blocks, block], candidate
    return line


def preferences_notice(text, read_with, *, limit):
    """The changed general preferences: the whole ``text`` when it is short and fits ``limit``, else one line that says
    how to read them (``read_with``). Without room for either there is nothing, and the next prompt tells it."""
    if text is not None and len(text) <= PREFERENCES_TEXT_LIMIT:
        whole = "The owner's preferences changed. They now read:\n\n" + text.strip()
        if len(whole) <= limit:
            return whole
    line = f"The owner's preferences changed. Read them before acting: {read_with}"
    return line if len(line) <= limit else ""
