"""Changing the text of an HTML page and nothing else: every tag, attribute, script and style stays byte for byte.

A *text run* is one stretch of character data between two tags or comments, with its character references decoded and
``\\r\\n`` read as ``\\n``. It is an *editable run* when at least one of its characters is not whitespace and it is not
inside ``script``, ``style``, ``title``, ``textarea``, ``noscript`` or ``template``; the reader finds the same runs in
the browser. An edit names its run by the run's exact text and by ``occurrence``, the position among the editable runs
with that same text in document order, so two equal texts can be told apart. All edits are matched in the original
source at once (they never see each other's result), and only the matched spans are replaced, by the new text escaped
for HTML text; everything between them is copied unchanged.

Nothing here touches the filesystem: ``apply_text_edits`` is a pure function of the source and the requested edits.
"""

from __future__ import annotations

import html as htmllib
from html.parser import HTMLParser

from qorqut_operations.contracts import DomainError

MAX_EDITS = 200
MAX_NEW_CHARS = 20_000
UNMATCHED = "The page's text could not be matched; reload the file and try again."
BLOCKED_TAGS = frozenset({"script", "style", "title", "textarea", "noscript", "template"})
# Elements without an end tag, so an unclosed one never stays on the stack (HTML's void elements).
VOID_TAGS = frozenset({"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source",
                       "track", "wbr"})


def invalid(message):
    return DomainError("validation_error", message)


def _checked_edits(edits):
    """The edits with exactly the three fields each, all of the allowed shape; ``validation_error`` otherwise."""
    if not isinstance(edits, list) or not 1 <= len(edits) <= MAX_EDITS:
        raise invalid(f"edits must be a list of 1 to {MAX_EDITS} edits")
    checked = []
    for edit in edits:
        if not isinstance(edit, dict) or set(edit) != {"old", "occurrence", "new"}:
            raise invalid("Each edit must hold exactly old, occurrence and new")
        old, occurrence, new = edit["old"], edit["occurrence"], edit["new"]
        if not isinstance(old, str):
            raise invalid("Each edit's old text must be a string")
        if isinstance(occurrence, bool) or not isinstance(occurrence, int) or occurrence < 1:
            raise invalid("Each edit's occurrence must be a positive integer")
        if not isinstance(new, str) or not new.strip():
            raise invalid("Each edit's new text must not be empty or only whitespace")
        if len(new) > MAX_NEW_CHARS:
            raise invalid(f"Each edit's new text must be at most {MAX_NEW_CHARS} characters")
        checked.append((old, occurrence, new))
    return checked


class _RunWalker(HTMLParser):
    """The text runs of one source as ``(start, end, text, blocked)`` in document order, spans in the original source.

    ``convert_charrefs=False`` lets each character data, entity and character reference event be seen, and ``getpos()``
    places it: a run starts at the first of those events and ends where the next tag, comment, declaration or the end of
    the source begins. The run's text is its decoded pieces joined, and it is ``blocked`` when an element that never
    carries editable text is open above it.
    """

    def __init__(self, source):
        super().__init__(convert_charrefs=False)
        self.source = source
        self.line_starts, position = [], 0
        for line in source.split("\n"):
            self.line_starts.append(position)
            position += len(line) + 1
        self.stack = []
        self.runs = []
        self.open_run = None

    def _offset(self):
        line, column = self.getpos()
        return self.line_starts[line - 1] + column

    def _close(self, end):
        run, self.open_run = self.open_run, None
        if run is not None:
            text = "".join(run[2]).replace("\r\n", "\n")
            self.runs.append((run[0], end, text, run[1]))

    def _text(self, data):
        if self.open_run is None:
            self.open_run = [self._offset(), any(tag in BLOCKED_TAGS for tag in self.stack), []]
        self.open_run[2].append(data)

    # Character data and the character references inside it, each event with its own position.
    def handle_data(self, data):
        self._text(data)

    def handle_entityref(self, name):
        self._text(htmllib.unescape(f"&{name};"))

    def handle_charref(self, name):
        self._text(htmllib.unescape(f"&#{name};"))

    # Everything that ends a run.
    def _boundary(self):
        self._close(self._offset())

    def handle_starttag(self, tag, attrs):
        self._boundary()
        if tag not in VOID_TAGS:
            self.stack.append(tag)

    def handle_startendtag(self, tag, attrs):
        self._boundary()

    def handle_endtag(self, tag):
        self._boundary()
        if tag in self.stack:
            del self.stack[len(self.stack) - 1 - self.stack[::-1].index(tag):]

    def handle_comment(self, data):
        self._boundary()

    def handle_decl(self, decl):
        self._boundary()

    def handle_pi(self, data):
        self._boundary()

    def unknown_decl(self, data):
        self._boundary()

    def close(self):
        super().close()
        self._close(len(self.source))


def text_runs(source):
    """Every text run of ``source`` as ``(start, end, text, blocked)``, in document order."""
    walker = _RunWalker(source)
    walker.feed(source)
    walker.close()
    return walker.runs


def editable_runs(source):
    """The runs the owner may change: not blank, and not inside ``script``, ``style``, ``title``, ``textarea``,
    ``noscript`` or ``template``."""
    return [run for run in text_runs(source) if not run[3] and run[2].strip()]


def apply_text_edits(source, edits):
    """``source`` with each named run's text replaced, and every other byte exactly as it was.

    ``edits`` is a list of 1 to ``MAX_EDITS`` objects ``{"old": str, "occurrence": int, "new": str}``; an edit is found
    by ``old`` and by its ``occurrence`` among the editable runs with that same text, both taken from the original
    source. A run named twice and an edit that finds no run refuse the whole save with ``conflict``; a malformed list
    is a ``validation_error``. Nothing is written by this function.
    """
    checked = _checked_edits(edits)
    runs = editable_runs(source)
    by_text = {}
    for position, run in enumerate(runs):
        by_text.setdefault(run[2], []).append(position)
    replacements, named = {}, set()
    for old, occurrence, new in checked:
        positions = by_text.get(old, [])
        if len(positions) < occurrence:
            raise DomainError("conflict", UNMATCHED)
        position = positions[occurrence - 1]
        if position in named:
            raise DomainError("conflict", UNMATCHED)
        named.add(position)
        replacements[position] = new
    pieces, cursor = [], 0
    for position in sorted(replacements):
        start, end = runs[position][:2]
        pieces.append(source[cursor:start])
        pieces.append(htmllib.escape(replacements[position], quote=False))
        cursor = end
    pieces.append(source[cursor:])
    return "".join(pieces)