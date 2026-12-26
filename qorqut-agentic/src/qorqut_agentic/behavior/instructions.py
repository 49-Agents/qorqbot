# Installations copy this file alone and run it there: standard library only, and nothing of this package.
import errno
import json
import os
import re
import stat
from pathlib import Path

PACKAGE = "runtime-instructions"
SNAPSHOT = ".qorqut/runtime-instructions.json"
HELPER = ".qorqut/agentic-instructions.py"
MAX_BYTES = 512 * 1024
ALWAYS_SKILLS = ("qorqut-role-chat-references", "qorqut-role-owner-input", "qorqut-role-action-recording")
FIRST_CONVERSATION_SKILLS = ("qorqut-role-get-set-up",)  # loaded as well while the owner is new
SKILL_ROOTS = {"codex": ".agents/skills", "claude-code": ".claude/skills"}
# Limits in characters, the interval in seconds.
SKILL_BUDGET = 120000
BOOTSTRAP_BUDGET = 160000 + SKILL_BUDGET
ACTIVITY_INTERVAL = 900
EXTENSION_REST_FILE = ".qorqut/extension-notes-{point}.md"
DISCOVERY_LINE_LIMIT = 220
_DISCOVERY_LIMIT = 6000
_PHRASE_LIMIT = 160
# Lookups that the base instructions tell every agent to make first; no skill gates them. The host's activity hook reads
# this name too, and accepts only a frozenset.
SKILL_GATE_UNGATED = frozenset({"context_find", "context_object", "context_expand", "context_home", "personal_get"})
SKILL_GATE_REFUSAL = ("Not run. `{{TOOL}}` is covered by the skill {{NAME}}, which you have not read in this "
                      "conversation. Read it in full now with the Skill tool, by that name, then make this call again.")
SKILL_GATE_REFUSAL_SEVERAL = ("Not run. `{{TOOL}}` is covered by the skills {{NAMES}}, which you have not read in this "
                              "conversation. Read each of them in full now with the Skill tool, by those names, then "
                              "make this call again.")
_TOKEN = re.compile(r"\{\{([A-Z][A-Z0-9_]*)\}\}")


def _fill(template, values):
    # In one pass, so that a token inside a value stays text.
    return _TOKEN.sub(lambda token: values[token[1]], template)


def _is_message(key, item):
    return (re.fullmatch("[a-z][a-z0-9-]*", key) and isinstance(item, dict) and isinstance(item.get("body"), str)
            and item["body"].strip() and isinstance(item.get("parameters"), list)
            and item["parameters"] == sorted(set(_TOKEN.findall(item["body"]))))


class Instructions:
    def __init__(self, document):
        if not (isinstance(document, dict) and document.get("format") == 1 and document.get("package") == PACKAGE
                and isinstance(document.get("messages"), dict)):
            raise ValueError("Invalid runtime instruction snapshot")
        for key, item in document["messages"].items():
            if not _is_message(key, item):
                raise ValueError("Invalid runtime instruction: " + key)
        self.document = document

    def render(self, key, **values):
        message = self.document["messages"][key]
        if set(values) != set(message["parameters"]) or not all(isinstance(value, str) for value in values.values()):
            raise ValueError("Runtime instruction arguments do not match: " + key)
        return _fill(message["body"], values)

    def bytes(self):
        return (json.dumps(self.document, sort_keys=True, ensure_ascii=False, separators=(",", ":")) + "\n").encode()


def from_catalog(read):
    """``read`` gives the text of a file of the instruction package, all from one state of the catalog."""
    index = json.loads(read("index.json"))
    if index.get("format") != 1 or not isinstance(index.get("entries"), list):
        raise ValueError("Invalid runtime instruction index")
    messages = {}
    for entry in index["entries"]:
        key = entry["id"]
        if key in messages or entry["path"] != f"messages/{key}.md":
            raise ValueError("Invalid runtime instruction path or duplicate ID")
        messages[key] = {"body": read(entry["path"]), "parameters": entry["parameters"]}
    return Instructions({"format": 1, "package": PACKAGE, "messages": messages})


def _is_link(info):
    # A Windows junction is a reparse point that S_ISLNK does not report.
    return bool(stat.S_ISLNK(info.st_mode)
                or getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0))


def _is_link_path(path):
    try:
        return _is_link(os.lstat(path))
    except OSError:
        return False


def from_prepared(registration_path):
    """Reads the snapshot beside the registration file, and never through a link."""
    path = Path(registration_path).parent / Path(SNAPSHOT).name
    if any(map(_is_link_path, path.parents)):
        raise ValueError("Runtime instruction directory cannot be a symlink")
    named = os.lstat(path)
    linked = OSError(errno.ELOOP, os.strerror(errno.ELOOP), str(path))
    if _is_link(named):
        raise linked
    # Not every system can refuse a link here, so the opened file must also be the one that had the name before.
    with open(os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)), "rb") as stream:
        info = os.fstat(stream.fileno())
        if not os.path.samestat(info, named):
            raise linked
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_BYTES:
            raise ValueError("Invalid runtime instruction snapshot file")
        data = stream.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ValueError("Runtime instruction snapshot exceeds its budget")
    return Instructions(json.loads(data))


def bootstrap_failure(instructions, *, code, message, pending, denial, temporary):
    if pending:
        return instructions.render("startup-pending")
    if temporary and not denial:
        text = instructions.render("startup-unavailable", CODE=code)
    else:
        text = instructions.render("startup-denied" if denial else "startup-repair", CODE=code, MESSAGE=message)
    return text + instructions.render("startup-fault")


def activity_reminder_due(*, checkpoint_enabled, event, state, now, reminder_at, work_at):
    return (not checkpoint_enabled and event == "PostToolUse" and state == "running"
            and now - max(reminder_at, work_at or 0) >= ACTIVITY_INTERVAL)


def completion_wrapper(instructions, correction):
    return instructions.render("completion-wrapper") + correction


def extension_notes(instructions, own, notes, limit, rest_file, *, separator="\n\n", spilled=()):
    """``own`` and the ``(extension, text)`` pairs that fit: ``(text, content for rest_file or None, notes shown)``.

    ``spilled`` pairs always go to the rest. With a rest the text ends with a pointer to the file, for which ``own`` is
    cut if it must be; a note never is."""
    framed, forced = ([instructions.render("extension-hook-text", NAME=name, TEXT=text) for name, text in pairs]
                      for pairs in (notes, spilled))

    def join(*texts):
        return separator.join(filter(None, texts))

    whole = join(own, *framed)
    if not forced and (not framed or len(whole) <= limit):
        return whole, None, len(framed)
    pointer = instructions.render("extension-hook-rest", FILE=rest_file)
    count = 0
    while count < len(framed) and len(join(own, *framed[:count + 1], pointer)) <= limit:
        count += 1
    if own and not count:
        room = limit - len(separator) - len(pointer)
        own = own if len(own) <= room else own[:max(room, 0)]
    return join(own, *framed[:count], pointer), separator.join(framed[count:] + forced), count


def skill_front_matter(text):
    """``name``, ``description`` and ``read_for`` of a SKILL.md, for plain, quoted, folded and literal values."""
    lines = text.replace("\r\n", "\n").split("\n")
    marks = [at for at, line in enumerate(lines) if line.strip() == "---"]
    if marks[:1] != [0] or len(marks) < 2:
        return {}
    found, block = {}, None
    for line in lines[1:marks[1]]:
        if block and (not line.strip() or line[0] in " \t"):
            found[block] = f"{found[block]} {line.strip()}".strip()
            continue
        block = None
        if match := re.match(r"([A-Za-z_][A-Za-z0-9_-]*):\s*(.*)$", line):
            key, value = match[1], match[2].strip()
            if not value or value[0] in ">|":
                block, value = key, ""
            elif value[0] in "\"'" and value[-1] == value[0] and len(value) > 1:
                value = value[1:-1]
            found[key] = value
    return {key: found[key] for key in ("name", "description", "read_for") if found.get(key)}


def _shorten(text, limit):
    text = " ".join(text.split())
    if len(text) <= limit:
        return text
    cut = text[:max(limit - 1, 1)]
    return (cut.rsplit(" ", 1)[0] or cut).rstrip(" ,;:.-") + "…"


def _first_sentence(text):
    return re.split(r"[.!?](?:\s|$)", " ".join(text.split()), maxsplit=1)[0]


def _through_link(path):
    return path.is_symlink() or any(parent.is_symlink() for parent in path.parents)


def installed_skills(workspace, runtime):
    """``[(name, front matter)]`` by name; the front matter of a skill that cannot be read is empty."""
    root = Path(workspace) / SKILL_ROOTS[runtime]
    try:
        if _through_link(root) or not root.is_dir():
            return []
        folders = sorted(child for child in root.iterdir() if child.is_dir() and not child.is_symlink())
    except OSError:
        return []
    found = []
    for folder in folders:
        path = folder / "SKILL.md"
        try:
            if path.is_symlink() or not path.is_file():
                continue
            front = skill_front_matter(path.read_text(encoding="utf-8")[:20000])
        except (OSError, UnicodeError):
            front = {}
        found.append((folder.name, front))
    return found


def unloaded_skills(skills, loaded=()):
    return [(name, front) for name, front in skills if name not in set(loaded)]


def discovery_entries(workspace, runtime, loaded=()):
    return unloaded_skills(installed_skills(workspace, runtime), loaded)


def render_discovery(instructions, entries):
    if not entries:
        return ""
    header = instructions.render("skill-discovery-header")

    def line(name, front, room):
        work = front.get("read_for") or _first_sentence(front.get("description", "")) or "Work this skill covers"
        for _ in range(200):
            text = instructions.render("skill-discovery-line", WORK=_shorten(work, room), NAME=name)
            over = len(text) - DISCOVERY_LINE_LIMIT
            if over <= 0 or room <= 8:
                break
            room = max(room - over, 8)
        return text

    room = _PHRASE_LIMIT
    while True:
        section = "\n".join([header, *(line(name, front, room) for name, front in entries)])
        if len(section) <= _DISCOVERY_LIMIT or room <= 8:
            return section
        room = int(room * 0.75)


def render_skill_discovery(instructions, workspace, runtime, loaded=()):
    return render_discovery(instructions, discovery_entries(workspace, runtime, loaded))


def skills_text(instructions, names, read, path_of, limit):
    """The full texts of the skills ``names`` within ``limit`` characters, with a note for each that is left out."""
    parts, notes = [instructions.render("skills-header")], []
    size = len(parts[0])
    for name in names:
        try:
            text = read(name)
        except (OSError, UnicodeError, KeyError):
            notes.append(f"- {name}: not available in this workspace; skipped.")
            continue
        block = f'<skill name="{name}" path="{path_of(name)}">\n{text}\n</skill>'
        if size + len(block) + 2 > limit - 250 * len(names):  # room for the notes
            notes.append(instructions.render("skills-omitted", NAME=name, PATH=path_of(name)))
        else:
            parts.append(block)
            size += len(block) + 2
    if notes:
        parts.append("\n".join(["Skill notes:", *notes]))
    return "\n\n".join(parts)


def render_skills(instructions, workspace, runtime, limit=SKILL_BUDGET, extra=(), names=None):
    def path_of(name):
        return Path(workspace) / SKILL_ROOTS[runtime] / name / "SKILL.md"

    def read(name):
        path = path_of(name)
        if _through_link(path):
            raise OSError("symlink")
        return path.read_text(encoding="utf-8").strip()

    return skills_text(instructions, (*ALWAYS_SKILLS, *extra) if names is None else names, read,
                       lambda name: str(path_of(name)), limit)


def render_skills_from_files(instructions, files, limit=SKILL_BUDGET):
    """``files`` maps paths in the workspace to bytes that are not written yet."""
    def path_of(name, runtime="claude-code"):
        return f"{SKILL_ROOTS[runtime]}/{name}/SKILL.md"

    return skills_text(instructions, ALWAYS_SKILLS, lambda name: bytes(files[path_of(name)]).decode("utf-8").strip(),
                       lambda name: f"{path_of(name)} (Claude Code) or {path_of(name, 'codex')} (Codex)", limit)


def skill_gate_tools(read_for):
    """The tool names and ``prefix_*`` patterns that stand in backticks."""
    return tuple(dict.fromkeys(re.findall(r"`([A-Za-z0-9][A-Za-z0-9_]*\*?)`", read_for or "")))


def skill_gate_map(workspace, runtime, loaded=()):
    return [(pattern, name) for name, front in discovery_entries(workspace, runtime, loaded)
            for pattern in skill_gate_tools(front.get("read_for"))]


def skill_gate_covers(pattern, tool):
    if tool in SKILL_GATE_UNGATED:
        return False
    return tool.startswith(pattern[:-1]) if pattern.endswith("_*") else tool == pattern


def skill_gate_refusal(instructions, tool, names):
    *others, last = names
    if others:
        key, template = "skill-gate-refusal-several", SKILL_GATE_REFUSAL_SEVERAL
        values = {"TOOL": tool, "NAMES": ", ".join(others) + " and " + last}
    else:
        key, template = "skill-gate-refusal", SKILL_GATE_REFUSAL
        values = {"TOOL": tool, "NAME": last}
    try:
        return instructions.render(key, **values)
    except (AttributeError, KeyError, ValueError):  # a snapshot from before these messages
        return _fill(template, values)
