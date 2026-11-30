"""Canonical runtime prose and pure hook policy; also usable as an isolated hook helper.

The host supplies a catalog reader or a prepared snapshot. There is deliberately
no runtime fallback to packaged defaults and no service, process or credential IO.
This module uses only the standard library so trusted preparation can copy it
beside an isolated native-client hook without importing the application.
"""

import errno
import json
import os
from pathlib import Path
import re
import stat

PACKAGE = "runtime-instructions"
SNAPSHOT = ".qorqut/runtime-instructions.json"
HELPER = ".qorqut/agentic-instructions.py"
MAX_BYTES = 512 * 1024
TOKEN = re.compile(r"\{\{([A-Z][A-Z0-9_]*)\}\}")

ALWAYS_SKILLS = (
    "qorqut-role-chat-references",
    "qorqut-role-owner-input", "qorqut-role-action-recording",
    "qorqut-plugin-email-management", "qorqut-role-project-tables",
    "qorqut-qorqbot-guide",
)
# Loaded with the always-loaded skills while the owner is new (the FIRST CONVERSATION and FIRST MESSAGE lines).
FIRST_CONVERSATION_SKILLS = ("qorqut-role-get-set-up",)
SKILL_ROOTS = {"codex": ".agents/skills", "claude-code": ".claude/skills"}
SKILL_BUDGET = 120000
# The ordered startup message combines the two previously separate deliveries.
# The mandatory part follows qorqut.agents.context.MAX_CONTEXT_CHARACTERS.
BOOTSTRAP_BUDGET = 160000 + SKILL_BUDGET
ACTIVITY_INTERVAL = 900


class Instructions:
    def __init__(self, document):
        if (not isinstance(document, dict) or document.get("format") != 1
                or document.get("package") != PACKAGE or not isinstance(document.get("messages"), dict)):
            raise ValueError("Invalid runtime instruction snapshot")
        self.document = document
        for key, item in document["messages"].items():
            if (not re.fullmatch(r"[a-z][a-z0-9-]*", key) or not isinstance(item, dict)
                    or not isinstance(item.get("body"), str) or not item["body"].strip()
                    or not isinstance(item.get("parameters"), list)
                    or sorted(set(TOKEN.findall(item["body"]))) != item["parameters"]):
                raise ValueError("Invalid runtime instruction: " + key)

    def render(self, key, **values):
        item = self.document["messages"][key]
        if set(values) != set(item["parameters"]) or any(not isinstance(v, str) for v in values.values()):
            raise ValueError("Runtime instruction arguments do not match: " + key)
        # Substitute once: values are data, never a second template or executable code.
        return TOKEN.sub(lambda match: values[match.group(1)], item["body"])

    def bytes(self):
        return (json.dumps(self.document, sort_keys=True, ensure_ascii=False, separators=(",", ":")) + "\n").encode()


def from_catalog(read):
    """Read one consistent catalog snapshot; the host owns the read transaction."""
    index = json.loads(read("index.json"))
    if index.get("format") != 1 or not isinstance(index.get("entries"), list):
        raise ValueError("Invalid runtime instruction index")
    messages = {}
    for entry in index["entries"]:
        key, path = entry["id"], entry["path"]
        if key in messages or path != "messages/" + key + ".md":
            raise ValueError("Invalid runtime instruction path or duplicate ID")
        messages[key] = {"body": read(path), "parameters": entry["parameters"]}
    return Instructions({"format": 1, "package": PACKAGE, "messages": messages})


def _is_link(info):
    """Whether a stat result describes a link rather than the file it points at.

    Windows has directory junctions beside symbolic links, and its stat calls both reparse points; where the field or
    the flag does not exist the result reads no more than ``S_ISLNK``."""
    return bool(stat.S_ISLNK(info.st_mode)
                or getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0))


def _links_elsewhere(path):
    """Whether a path is a link; a path that is not there is not one."""
    try:
        return _is_link(os.lstat(path))
    except OSError:
        return False


def _open_without_a_final_link(path):
    """Open a regular file whose final name is never a link, with what each system's standard library offers.

    The systems that have the flag refuse the link inside the open itself. Every system also reads the name before the
    open and then requires the opened file to be the very file it read, so a link at the name, and a file swapped in
    between the two reads, are refused too. A refusal is the error the flag itself raises, so callers see no new
    error type."""
    before = os.lstat(path)
    if _is_link(before):
        raise OSError(errno.ELOOP, os.strerror(errno.ELOOP), str(path))
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0))
    try:
        opened = os.fstat(descriptor)
        if (opened.st_dev, opened.st_ino) != (before.st_dev, before.st_ino):
            raise OSError(errno.ELOOP, os.strerror(errno.ELOOP), str(path))
    except BaseException:
        os.close(descriptor)
        raise
    return descriptor


def from_prepared(registration_path):
    """Read the prepared, bounded local copy even while the service is unavailable."""
    path = Path(registration_path).parent / Path(SNAPSHOT).name
    if any(_links_elsewhere(parent) for parent in path.parents):
        raise ValueError("Runtime instruction directory cannot be a symlink")
    descriptor = _open_without_a_final_link(path)
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_BYTES:
            raise ValueError("Invalid runtime instruction snapshot file")
        data = stream.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ValueError("Runtime instruction snapshot exceeds its budget")
    return Instructions(json.loads(data))


def bootstrap_failure(instructions, *, code, message, pending, denial, temporary):
    """Choose recovery behavior without altering identity or permission decisions."""
    if pending:
        return instructions.render("startup-pending")
    key = "startup-denied" if denial else "startup-unavailable" if temporary else "startup-repair"
    values = {"CODE": code}
    if key != "startup-unavailable":
        values["MESSAGE"] = message
    return instructions.render(key, **values) + instructions.render("startup-fault")


def activity_reminder_due(*, checkpoint_enabled, event, state, now, reminder_at, work_at):
    return (not checkpoint_enabled and event == "PostToolUse" and state == "running"
            and now - max(reminder_at, work_at or 0) >= ACTIVITY_INTERVAL)


def completion_wrapper(instructions, correction):
    return instructions.render("completion-wrapper") + correction


# Where the texts of extensions that do not fit the room at a point are written in the agent's workspace, one file per
# point, as the start context that does not fit is written to ``.qorqut/startup-context.md``.
EXTENSION_REST_FILE = ".qorqut/extension-notes-{point}.md"


def extension_notes(instructions, own, notes, limit, rest_file, *, separator="\n\n", spilled=()):
    """Qorqbot's own text at a point followed by the texts of extensions, as ``(text, rest, count)``.

    ``notes`` are ``(extension name, text)`` pairs in delivery order; each is framed by ``extension-hook-text``. With no
    notes, or when they all fit ``limit`` after ``own``, ``own`` is returned as it is with the framed notes after it. Otherwise
    notes are shown in order while they and the ``extension-hook-rest`` sentence fit; that one and every later one go to
    ``rest`` (the content for ``rest_file``), and the text ends with the sentence that points to the file. The sentence is
    always delivered: when it does not fit after ``own`` even with no note shown, ``own`` is cut as far as it needs. No
    extension text is cut. ``count`` is how many notes are shown. ``spilled`` are notes that go to ``rest`` whatever the
    room, after those of ``notes`` that did not fit; with any, the pointing sentence is delivered."""
    framed = [instructions.render("extension-hook-text", NAME=name, TEXT=text) for name, text in notes]
    forced = [instructions.render("extension-hook-text", NAME=name, TEXT=text) for name, text in spilled]
    whole = separator.join(filter(None, (own, *framed)))
    if not forced and (not framed or len(whole) <= limit):
        return whole, None, len(framed)
    pointer = instructions.render("extension-hook-rest", FILE=rest_file)
    shown = []
    for text in framed:
        if len(separator.join(filter(None, (own, *shown, text, pointer)))) > limit:
            break
        shown.append(text)
    if not shown and own and len(own) + len(separator) + len(pointer) > limit:
        own = own[:max(limit - len(separator) - len(pointer), 0)]
    return (separator.join(filter(None, (own, *shown, pointer))), separator.join(framed[len(shown):] + forced),
            len(shown))


DISCOVERY_SKIPPED = ("role",)  # /role is the first message of every conversation: it is loaded, not discovered.
DISCOVERY_LINE_LIMIT = 220
DISCOVERY_SECTION_LIMIT = 6000
DISCOVERY_PHRASE_LIMIT = 160  # A skill's own phrase is under 120; a description's first sentence is cut to this.


def skill_front_matter(text):
    """The `name`, `description` and `read_for` values of a SKILL.md, read without a YAML library.

    Plain, quoted and folded (``>``) or literal (``|``) one-key values are understood; anything else is ignored.
    """
    lines = text.replace("\r\n", "\n").split("\n")
    if not lines or lines[0].strip() != "---":
        return {}
    block = []
    for line in lines[1:]:
        if line.strip() == "---":
            break
        block.append(line)
    else:
        return {}
    found, index = {}, 0
    while index < len(block):
        match = re.match(r"([A-Za-z_][A-Za-z0-9_-]*):\s*(.*)$", block[index])
        index += 1
        if not match:
            continue
        key, value = match.group(1), match.group(2).strip()
        if value[:1] in ">|":
            parts = []
            while index < len(block) and (not block[index].strip() or block[index][:1] in " \t"):
                parts.append(block[index].strip())
                index += 1
            value = " ".join(part for part in parts if part)
        elif value[:1] in "\"'" and value[-1:] == value[:1] and len(value) > 1:
            value = value[1:-1]
        found[key] = value
    return {key: found[key] for key in ("name", "description", "read_for") if found.get(key)}


def _shorten(text, limit):
    text = " ".join(text.split())
    if len(text) <= limit:
        return text
    cut = text[:max(limit - 1, 1)].rsplit(" ", 1)[0] or text[:max(limit - 1, 1)]
    return cut.rstrip(" ,;:.-") + "…"


def _first_sentence(text):
    text = " ".join(text.split())
    match = re.search(r"[.!?](?:\s|$)", text)
    return text[:match.start()] if match else text


def installed_skills(workspace, runtime):
    """``[(name, front matter)]`` for every skill folder installed for this agent, by name; unreadable ones are kept
    with an empty front matter so that no installed skill goes unlisted."""
    root = Path(workspace) / SKILL_ROOTS[runtime]
    try:
        if root.is_symlink() or any(parent.is_symlink() for parent in root.parents) or not root.is_dir():
            return []
        children = sorted(child for child in root.iterdir() if child.is_dir() and not child.is_symlink())
    except OSError:
        return []
    found = []
    for child in children:
        path = child / "SKILL.md"
        try:
            if path.is_symlink() or not path.is_file():
                continue
            front = skill_front_matter(path.read_text(encoding="utf-8")[:20000])
        except (OSError, UnicodeError):
            front = {}
        found.append((child.name, front))
    return found


def discovery_entries(workspace, runtime, loaded=()):
    """The installed skills the "Skills to read first" section lists: all but ``role`` and those loaded in full."""
    skipped = set(DISCOVERY_SKIPPED) | set(loaded)
    return [(name, front) for name, front in installed_skills(workspace, runtime) if name not in skipped]


def render_skill_discovery(instructions, workspace, runtime, loaded=()):
    """The "for this kind of work, read this skill first" section: one line for each installed skill that is not loaded in full.

    ``loaded`` names the skills this start already carries in full. The ``role`` skill is never listed. A skill
    brings its own short phrase as `read_for` in its front matter; without one its line is built from the first
    sentence of its description. Returns "" when nothing is left to list.
    """
    entries = discovery_entries(workspace, runtime, loaded)
    if not entries:
        return ""
    suffix = runtime  # Claude Code reads a skill by name; Codex opens the file, so its lines carry the path.
    header = instructions.render("skill-discovery-header-" + suffix)

    def build(phrase_limit):
        lines = []
        for name, front in entries:
            path = f"{SKILL_ROOTS[runtime]}/{name}/SKILL.md"
            work = front.get("read_for") or _first_sentence(front.get("description", "")) or "Work this skill covers"
            room = phrase_limit
            for _ in range(200):
                where = {"PATH": path} if runtime == "codex" else {}
                line = instructions.render("skill-discovery-line-" + suffix, WORK=_shorten(work, room),
                                           NAME=name, **where)
                over = len(line) - DISCOVERY_LINE_LIMIT
                if over <= 0 or room <= 8:
                    break
                room = max(room - over, 8)  # Only this line gets shorter.
            lines.append(line)
        return header + "\n" + "\n".join(lines)

    phrase_limit = DISCOVERY_PHRASE_LIMIT
    section = build(phrase_limit)
    while len(section) > DISCOVERY_SECTION_LIMIT and phrase_limit > 8:
        phrase_limit = int(phrase_limit * 0.75)
        section = build(phrase_limit)
    return section


def render_skills(instructions, workspace, runtime, limit=SKILL_BUDGET, extra=()):
    root = Path(workspace) / SKILL_ROOTS[runtime]
    header = instructions.render("skills-header")
    parts, notes, size = [header], [], len(header)
    names = (*ALWAYS_SKILLS, *extra)
    for name in names:
        path = root / name / "SKILL.md"
        try:
            if path.is_symlink() or any(parent.is_symlink() for parent in path.parents):
                raise OSError("symlink")
            text = path.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeError):
            notes.append(f"- {name}: not available in this workspace; skipped.")
            continue
        block = f'<skill name="{name}" path="{path}">\n{text}\n</skill>'
        if size + len(block) + 2 > limit - 250 * len(names):
            notes.append(instructions.render("skills-omitted", NAME=name, PATH=str(path)))
            continue
        parts.append(block)
        size += len(block) + 2
    if notes:
        parts.append("Skill notes:\n" + "\n".join(notes))
    return "\n\n".join(parts)


# The skill-read gate (Claude Code). A tool a listed skill's `read_for` names in backticks is refused until that skill
# has been read in this conversation. `name_*` covers every tool whose name starts with `name_`; any other token is an
# exact tool name. A skill without a backticked tool in its `read_for` (or without a `read_for`) is not gated.
SKILL_GATE_TOKEN = re.compile(r"`([A-Za-z0-9][A-Za-z0-9_]*\*?)`")
SKILL_GATE_REFUSAL = ("Not run. `{{TOOL}}` is covered by the skill {{NAME}}, which you have not read in this "
                      "conversation. Read it in full now with the Skill tool, by that name, then make this call again.")
SKILL_GATE_REFUSAL_SEVERAL = ("Not run. `{{TOOL}}` is covered by the skills {{NAMES}}, which you have not read in this "
                              "conversation. Read each of them in full now with the Skill tool, by those names, then "
                              "make this call again.")


def skill_gate_tools(read_for):
    """The tool names and ``prefix_*`` patterns a `read_for` value names in backticks, in order."""
    return tuple(dict.fromkeys(SKILL_GATE_TOKEN.findall(read_for or "")))


def skill_gate_map(workspace, runtime, loaded=()):
    """``[(pattern, skill)]`` for every skill the discovery section lists for this agent; the same skills, by the same
    rule, so the gate and the section cannot name different skills."""
    return [(pattern, name) for name, front in discovery_entries(workspace, runtime, loaded)
            for pattern in skill_gate_tools(front.get("read_for"))]


def skill_gate_covers(pattern, tool):
    return tool.startswith(pattern[:-1]) if pattern.endswith("_*") else tool == pattern


def skill_gate_refusal(instructions, tool, names):
    """The refusal for one tool and the unread skills that cover it. A snapshot without these messages uses the same
    wording built in."""
    names = list(names)
    several = len(names) > 1
    key = "skill-gate-refusal-several" if several else "skill-gate-refusal"
    joined = ", ".join(names[:-1]) + " and " + names[-1] if several else names[0]
    values = {"TOOL": tool, **({"NAMES": joined} if several else {"NAME": joined})}
    try:
        return instructions.render(key, **values)
    except (AttributeError, KeyError, ValueError):
        template = SKILL_GATE_REFUSAL_SEVERAL if several else SKILL_GATE_REFUSAL
        return TOKEN.sub(lambda match: values[match.group(1)], template)
