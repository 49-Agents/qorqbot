from __future__ import annotations

from qorqut_operations.contracts import DomainError

from .reader import SharedContextReader
from .schemas import PERSONAL_HIDDEN

TYPES = 8
TYPE_CHARS = 30
SUMMARY_CHARS = 240
MAX_CHARACTERS = 6000
PERSONAL_CHARACTERS = 3000
PERSONAL_MEMBERS = 8
PERSONAL_MEMBER_CHARS = 220
TRUNCATED = "\n[truncated; read the rest with context_home, context_find, context_object and context_expand]"
STABLE_UNAVAILABLE = "The published Context cannot be read now; call context_home for its current state."
_HEAD = "Shared Context (published graph)"
_NOT_INITIALIZED = (
    "Not initialized: no published Context revision exists yet, so there is nothing to read. This is not an empty graph; "
    "context reads report the same state until the first revision is published.")
_EMPTY = ("Initialized and empty: no nodes or relationships are published yet. The same published graph is shared by every "
          "registered agent.")
_HOLDS = ("One published graph shared by every registered agent; drafts are never shown. It records the people, companies, "
          "projects, terms and other things that have been filed, how they relate, and the notes and sources about them.")
_READS = (
    "None of its nodes are listed here. When a message names someone or something you cannot place, look it up before "
    "asking: context_find(query) takes a name or a question and returns the most relevant records first; "
    "context_object(ref) reads one record with its relationships; context_expand(ref) shows what a node is connected to; "
    "context_home pages every node (follow page.next_cursor). Every response names the published revision it was read at. "
    "Notes are separate records, not graph nodes: find them with context_find(kind=note) and open note:ID with "
    "context_object.")
_OWNER = (
    "About the owner (personal record {}): the one store of what the owner has told us about themselves. Use it. Never ask "
    "the owner for a fact this record holds. Before you ask the owner anything about themselves, or build a form of such "
    "questions, read personal_get fresh (every field, or only the fields you name), fill in what it holds and ask only for "
    "what is missing; the personal-record skill explains how. Ordubashy maintains it with personal_set; other agents pass "
    "new personal facts to Ordubashy through the existing inbox, with the source and date.")


def _clip(value, limit):
    """On one line; a cut text ends with an ellipsis."""
    text = " ".join(str(value).split())
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def _types(types, stable):
    if stable:
        names = sorted({_clip(item["type"], TYPE_CHARS) for item in types if item.get("type")})
        return names and f"Node types: {', '.join(names)}."
    counts = [f"{_clip(item['type'], TYPE_CHARS)} {item['count']}" for item in types[:TYPES]]
    return counts and f"Nodes by type: {', '.join(counts)}" + ("; other types fewer." if len(types) > TYPES else ".")


def _personal(record):
    """The facts of the owner's record, the shortest first so that names and dates fit; what is left out is named."""
    lines, facts, more = [_OWNER.format(record["ref"])], [], []
    summary = _clip(record.get("summary") or "", SUMMARY_CHARS)
    if summary:
        lines.append(summary)
    for name, members in (record.get("attributes") or {}).items():
        if members and name not in PERSONAL_HIDDEN:
            whole = [" ".join(str(member).split()) for member in members]
            shown = [_clip(member, PERSONAL_MEMBER_CHARS) for member in whole[:PERSONAL_MEMBERS]]
            facts.append((f"- {name}: " + "; ".join(shown), name, shown != whole))
    used = len("\n".join(lines))
    for line, name, cut in sorted(facts, key=lambda fact: (len(fact[0]), fact[1])):
        fits = used + len(line) + 1 <= PERSONAL_CHARACTERS
        if fits:
            lines.append(line)
            used += len(line) + 1
        if cut or not fits:
            more.append(name)
    if more:
        lines.append(f"The record holds more under: {', '.join(sorted(more))}. Read personal_get for all of it.")
    return lines


def render_home(dto, *, characters=MAX_CHARACTERS, types=None, stable=False) -> str:
    """``types`` are those of ``entity_types``. ``stable`` leaves out all that changes whenever the graph grows.

    ``characters`` bounds the text without the owner's record, which has a bound of its own.
    """
    state = dto.get("status")
    if state == "not_initialized":
        return f"{_HEAD}\n{_NOT_INITIALIZED}"
    if state != "ready":
        code = (dto.get("reason") or {}).get("code") or "unknown"
        return f"{_HEAD}\n" + (STABLE_UNAVAILABLE if stable else (
            f"Unavailable ({code}): the published Context cannot be read now. This is not an empty graph; do not conclude "
            "that nothing is known. Retry later or report it to the owner."))
    totals = dto["totals"]
    summary = None if stable else (f"Revision {dto['revision']}: {totals['nodes']} nodes, {totals['edges']} relationships, "
                                   f"{totals['sources']} sources, {totals['events']} events.")
    lines = [summary, _EMPTY] if dto["empty"] else [summary, _HOLDS, _types(types or [], stable), _READS]
    text = "\n".join(filter(None, [_HEAD, *lines]))
    if dto["empty"]:
        return text
    if len(text) > characters:
        text = text[:characters - len(TRUNCATED)].rstrip() + TRUNCATED
    record = dto.get("personal_context")
    if record:
        title, _, rest = text.partition("\n")
        text = "\n".join([title, *_personal(record), rest])
    return text


class PublishedContextText:
    """Every agent reads the same graph, so the project that the host names changes nothing."""

    def __init__(self, reader: SharedContextReader, *, characters=MAX_CHARACTERS):
        if not isinstance(reader, SharedContextReader):
            raise TypeError("PublishedContextText requires a SharedContextReader")
        self.reader, self.characters = reader, characters

    def status(self) -> dict:
        return self.reader.status()

    def home_text(self, project_id=None) -> str:
        return self._text(False)

    def stable_home_text(self, project_id=None) -> str:
        return self._text(True)

    def _text(self, stable):
        types = None
        try:
            dto = self.reader.home(limit=1)
            if dto["status"] == "ready" and not dto["empty"]:
                types = self.reader.entity_types(revision=dto["revision"]).get("types")
        except (DomainError, OSError):
            dto = {"status": "unavailable", "reason": {"code": "read_failed"}}
        return render_home(dto, characters=self.characters, types=types, stable=stable)
