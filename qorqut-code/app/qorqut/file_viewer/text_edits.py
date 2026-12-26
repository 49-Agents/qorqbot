"""Changes the text of an HTML page and nothing else.

A run is the character data between two tags or comments, references decoded and CRLF read as LF; an edit names it by
its exact text and its 1-based occurrence among editable runs with that text.
"""
from __future__ import annotations

import html as htmllib
from html.parser import HTMLParser

from qorqut_operations.contracts import DomainError

MAX_EDITS = 200
MAX_NEW_CHARS = 20_000
UNMATCHED = "The page's text could not be matched; reload the file and try again."
BLOCKED_TAGS = frozenset({"script", "style", "title", "textarea", "noscript", "template"})
VOID_TAGS = frozenset({"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source",
                       "track", "wbr"})


def invalid(message):
    return DomainError("validation_error", message)


def _checked_edits(edits):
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


class _Runs(HTMLParser):

    def __init__(self, source):
        super().__init__(convert_charrefs=False)
        self.line_starts, position = [], 0
        for line in source.split("\n"):
            self.line_starts.append(position)
            position += len(line) + 1
        self.stack, self.runs, self.current = [], [], None
        self.feed(source)
        super().close()
        self._end(len(source))

    def _offset(self):
        line, column = self.getpos()
        return self.line_starts[line - 1] + column

    def _end(self, end):
        if self.current:
            start, blocked, pieces = self.current
            self.runs.append((start, end, "".join(pieces).replace("\r\n", "\n"), blocked))
            self.current = None

    def handle_data(self, data):
        if not self.current:
            self.current = (self._offset(), any(tag in BLOCKED_TAGS for tag in self.stack), [])
        self.current[2].append(data)

    def handle_entityref(self, name):
        self.handle_data(htmllib.unescape(f"&{name};"))

    def handle_charref(self, name):
        self.handle_data(htmllib.unescape(f"&#{name};"))

    def _boundary(self, *_):
        self._end(self._offset())

    handle_startendtag = handle_comment = handle_decl = handle_pi = unknown_decl = _boundary

    def handle_starttag(self, tag, attrs):
        self._boundary()
        if tag not in VOID_TAGS:
            self.stack.append(tag)

    def handle_endtag(self, tag):
        self._boundary()
        if tag in self.stack:
            del self.stack[len(self.stack) - 1 - self.stack[::-1].index(tag):]


def apply_text_edits(source, edits):
    """``edits``: [{"old", "occurrence", "new"}], all matched against the original ``source``."""
    checked = _checked_edits(edits)
    spans = {}
    for start, end, text, blocked in _Runs(source).runs:
        if not blocked and text.strip():
            spans.setdefault(text, []).append((start, end))
    replacements = {}
    for old, occurrence, new in checked:
        found = spans.get(old, [])
        if len(found) < occurrence or found[occurrence - 1] in replacements:
            raise DomainError("conflict", UNMATCHED)
        replacements[found[occurrence - 1]] = new
    pieces, cursor = [], 0
    for (start, end), new in sorted(replacements.items()):
        pieces += source[cursor:start], htmllib.escape(new, quote=False)
        cursor = end
    return "".join(pieces) + source[cursor:]
