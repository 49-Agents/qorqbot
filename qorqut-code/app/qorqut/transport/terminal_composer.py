"""Tells from a styled ``tmux capture-pane -p -e`` screen whether an agent's client can take typed input.

Only a layout this module knows reads as ready; everything else fails closed. Wording is searched in client chrome alone,
never in typed text or the conversation, so a message that mentions "sign in" cannot look like a dialog.
"""

from dataclasses import dataclass
from functools import cached_property
import hashlib
import re

REGION_ROWS, STATUS_ROWS_ABOVE, MAX_REPLACED_ROWS = 14, 2, 64
SGR = re.compile(r"\x1b\[([0-9;:]*)m")
OTHER_ESCAPES = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-ln-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])")
MARKERS = {
    "codex": re.compile(r"\s*› ?"),
    # Claude Code may draw a no-break space after its marker.
    "claude": re.compile(r"\s*(?:[│|]\s*)?[>❯][ \xa0]?"),
}
MENU_ITEM = re.compile(r"\s*\d+[.)]\s")
RULE = re.compile(r"\s*[╭╰│]?[─━═-]{8,}")
MODAL_PHRASES = (
    "do you trust", "trust the contents", "trust this folder", "do you want to", "would you like to", "yes, proceed",
    "yes, and don", "yes, allow", "don't ask again", "(y/n)", "[y/n]", "press enter to", "enter to confirm",
    "enter to select", "esc to cancel", "esc to go back", "select model", "choose a model", "sign in", "log in",
    "please login", "api key", "update available", "update now", "resume a previous", "session expired")
BUSY_HINTS = ("esc to interrupt", "ctrl+c to interrupt", "tab to queue", "esc again to")
# In this client mode the submit key itself would stop the running turn.
INTERRUPT_HINTS = ("enter to interrupt",)
BUSY_STATUS = re.compile(r"\W*(?:working|thinking|compacting|running|processing)\b.*(?:\(|…|\.\.\.)", re.IGNORECASE)
PLACEHOLDER = re.compile(r"\[Pasted[^\]\n]{0,80}\]", re.IGNORECASE)
PLACEHOLDER_COUNT = re.compile(r"\+\s*(\d+)\s+lines?|(\d+)\s+chars?", re.IGNORECASE)
FOOTER_PHRASES = (
    "for shortcuts", "context left", "context used", "shift+tab", "ctrl+", "esc to", "tab to", "accept edits",
    "plan mode", "bypass permissions", "auto-accept", "tokens", "/status", "? for", "f2 to view", "paste again to expand")
# Claude Code lists the conversation and its running background agents below its footer.
AGENT_MAIN = re.compile(r"\s{0,4}●\s+main\s*$")
AGENT_ROW = re.compile(r"\s{0,4}[◯○]\s+\S")


@dataclass(frozen=True)
class Reading:
    """``state``: empty, text, busy, modal, unrecognized, pasted (with ``expect``) or editable (with ``allow_text``)."""

    state: str
    reason: str
    fingerprint: str
    busy: bool = False
    clear_passes: int = 0

    @property
    def ready(self):
        return self.state == "empty"


def _says(texts, phrases):
    return any(phrase in text.lower() for text in texts for phrase in phrases)


def _busy_row(text):
    return _says([text], BUSY_HINTS) or bool(BUSY_STATUS.match(text.strip()))


class _Row:
    """``cells`` holds ``(character, style)``; style is inverse, dim, tinted or plain."""

    def __init__(self, cells):
        self.cells = cells
        self.text = "".join(char for char, _ in cells)
        self.blank = not self.text.strip()
        self.rule = bool(RULE.match(self.text))

    @cached_property
    def styles(self):
        return {style for char, style in self.cells if char.strip()}

    @cached_property
    def chrome(self):
        return self.blank or self.rule or self.styles <= {"dim", "inverse"}

    @cached_property
    def footer(self):
        return self.chrome or _says([self.text], FOOTER_PHRASES)

    @cached_property
    def codex_status(self):
        """``  <label> · <path>`` in tints; typed text has the default colour, which only the separator may share."""
        styles = {style for char, style in self.cells if char.strip() and char != "·"}
        return self.text[:1].isspace() and " · " in self.text and "tinted" in styles and "plain" not in styles

    @property
    def typed(self):
        """Without a trailing dim run, which is a client's hint."""
        end = len(self.cells)
        while end and (self.cells[end - 1][1] == "dim" or not self.cells[end - 1][0].strip()):
            end -= 1
        return self.text[:end]


def _restyle(state, parameters):
    """State is ``(dim, inverse, colour)``; an indexed colour is ``(5, n)``, a direct one ``(2, r, g, b)``."""
    dim, inverse, colour = state
    codes = [int(code or 0) for code in re.split("[;:]", parameters)]
    while codes:
        code = codes.pop(0)
        if code == 0:
            dim, inverse, colour = False, False, None
        elif code in (2, 22):
            dim = code == 2
        elif code in (7, 27):
            inverse = code == 7
        elif code == 39:
            colour = None
        elif 30 <= code <= 37 or 90 <= code <= 97:
            colour = code
        elif code in (38, 48):
            size = {5: 2, 2: 4}.get(codes[0] if codes else None)
            if size is None or len(codes) < size:
                break
            if code == 38:
                colour = tuple(codes[:size])
            del codes[:size]
    return dim, inverse, colour


def _gray(colour):
    match colour:
        case 90 | (5, 8):
            return True
        case (5, index):
            return 238 <= index <= 250
        case (2, *levels):
            return max(levels) - min(levels) <= 16 and 70 <= max(levels) <= 190
    return False


def _parse(raw):
    state, rows = (False, False, None), []
    for line in raw.split("\n"):
        cells = []
        for index, part in enumerate(SGR.split(line)):
            if index % 2:
                state = _restyle(state, part)
                continue
            dim, inverse, colour = state
            style = "inverse" if inverse else "dim" if dim or _gray(colour) else "plain" if colour is None else "tinted"
            cells += [(char, style) for char in OTHER_ESCAPES.sub("", part)]
        while cells and cells[-1][0] == " " and cells[-1][1] != "inverse":
            cells.pop()
        rows.append(_Row(cells))
    return rows


def _without_agent_list(client, rows, start):
    """Claude Code's agent list counts only whole and in its place: below the input box and a blank row, nothing else under it."""
    ruled = False
    for index in range(start, len(rows)) if client == "claude" else ():
        if rows[index].rule:
            ruled = True
        elif AGENT_MAIN.match(rows[index].text):
            if ruled and rows[index - 1].blank and all(
                    row.blank or row.chrome and AGENT_ROW.match(row.text) for row in rows[index + 1:]):
                return rows[start:index]
            break
    return rows[start:]


def _only_chrome(client, rows, start):
    separated = False
    for row in _without_agent_list(client, rows, start):
        separated = separated or row.blank
        # Codex's status line counts only once a blank row has parted it from the composer.
        if not (row.footer or client == "codex" and separated and row.codex_status):
            return False
    return True


def _obstacle(client, rows, top, end, allow_busy):
    """``((state, reason, busy) or None, running)`` from the rows above ``top`` and from ``end`` on."""
    above = [row.text for row in rows[max(0, top - STATUS_ROWS_ABOVE):top]]
    below = [row.text for row in _without_agent_list(client, rows, end)]
    if _says(below, MODAL_PHRASES):
        return ("modal", "modal_dialog", False), False
    interrupts = _says(above + below, INTERRUPT_HINTS)
    # The conversation is just above, so only a keystroke hint counts there and not a sentence shaped like a status line.
    running = interrupts or _says(above, BUSY_HINTS) or any(map(_busy_row, below))
    if running and not allow_busy:
        return ("busy", "turn_running", False), True
    return ("busy", "enter_interrupts", True) if interrupts else None, running


def _placeholder_fits(content, text):
    counted = PLACEHOLDER_COUNT.search(content)
    lines, chars = counted.groups() if counted else (None, None)
    if lines is not None:
        return 0 <= int(lines) - text.count("\n") <= 2
    return chars is None or abs(int(chars) - len(text)) <= 2


def _paste_end(rows, first, offset, text):
    """The composer's last row when it holds exactly ``text``, wrapping aside, else None."""
    def content(line):
        return line.strip().strip("│|").strip()

    placeholder = content(rows[first].text[offset:])
    if PLACEHOLDER.fullmatch(placeholder):
        return first if _placeholder_fits(placeholder, text) else None
    want, seen, end = "".join(text.split()), "", None
    for index in range(first, len(rows)):
        if seen == want or index > first and rows[index].rule:
            break
        seen += "".join(content(rows[index].typed[offset if index == first else 0:]).split())
        if not want.startswith(seen):
            return None
        end = index
    if end is None or seen != want:
        return None
    # Pasted trailing newlines leave the cursor on further blank rows.
    for row in rows[end + 1:end + 1 + text[len(text.rstrip()):].count("\n")]:
        if not row.blank:
            break
        end += 1
    return end


def _pasted(client, rows, prompts, text, cursor, allow_busy):
    for first, offset in reversed(prompts.items()):
        if client == "claude" and not (first and rows[first - 1].rule):
            continue
        end = _paste_end(rows, first, offset, text)
        if (end is None or not _only_chrome(client, rows, end + 1)
                or cursor and cursor[2] and not first <= cursor[1] <= end):
            continue
        obstacle, running = _obstacle(client, rows, first, end + 1, allow_busy)
        return obstacle or ("pasted", "paste_in_composer", running)
    return "text", "paste_not_in_composer"


def _editable(client, rows, row, cursor, running):
    if client == "claude":
        end = next((index for index in range(row + 1, len(rows)) if rows[index].rule), row)
    else:
        end = next((index for index in range(row + 1, len(rows)) if rows[index].footer), len(rows))
    if not cursor or not cursor[2] or not row <= cursor[1] < end:
        return "unrecognized", "cursor_outside_composer", running
    if end - row > MAX_REPLACED_ROWS:
        return "unrecognized", "composer_too_large_to_replace", running
    return "editable", "editable_composer", running, max(1, 2 * (end - row))


def _classify(client, raw, cursor, expect, allow_busy, allow_text):
    if client not in MARKERS:
        return "unrecognized", "unsupported_client"
    rows = _parse(raw)
    filled = [index for index, row in enumerate(rows) if not row.blank]
    if not filled:
        return "unrecognized", "blank_screen"
    last = filled[-1]
    prompts = {index: match.end() for index in range(max(0, last - REGION_ROWS + 1) if expect is None else 0, last + 1)
               if (match := MARKERS[client].match(rows[index].text))}
    if expect is not None:
        return _pasted(client, rows, prompts, expect, cursor, allow_busy)
    if not prompts:
        bottom = [rows[index].text for index in filled[-6:]]
        if _says(bottom, MODAL_PHRASES):
            return "modal", "modal_dialog"
        return ("busy", "turn_running") if any(map(_busy_row, bottom)) else ("unrecognized", "no_composer")
    row, start = prompts.popitem()
    if MENU_ITEM.match(rows[row].text[start:]):
        return "modal", "selection_menu"
    if row - 1 in prompts:
        return "unrecognized", "ambiguous_composer"
    top = row
    if client == "claude":
        if row and rows[row - 1].rule:
            top = row - 1
        elif row + 1 == len(rows) or not rows[row + 1].rule:
            return "unrecognized", "no_input_box"
    obstacle, running = _obstacle(client, rows, top, row + 1, allow_busy)
    if obstacle:
        return obstacle
    if allow_text:
        return _editable(client, rows, row, cursor, running)
    # Dim placeholder text and the inverse cursor cell are not typed text.
    cells = rows[row].cells[start:]
    while cells and cells[-1][0] in "│|":
        cells.pop()
    if any(char.strip() and style != "dim" and (index or style != "inverse") for index, (char, style) in enumerate(cells)):
        return "text", "composer_not_empty", running
    if cursor and cursor[2]:
        if cursor[1] != row:
            return "text", "cursor_elsewhere", running
        if abs(cursor[0] - start) > 1:
            return "text", "cursor_moved", running
    elif not _only_chrome(client, rows, row + 1):
        return "text", "continuation_text", running
    return "empty", "empty_composer_running" if running else "empty_composer", running


def read(client, raw, cursor=None, expect=None, allow_busy=False, allow_text=False):
    """``cursor`` is tmux's ``(x, y, visible)``. ``expect`` is text just pasted; ``allow_text`` accepts a draft to replace."""
    fingerprint = hashlib.sha256(f"{raw}\0{cursor!r}".encode("utf-8", "replace")).hexdigest()
    state, reason, *rest = _classify(client, raw, cursor, expect, allow_busy, allow_text)
    return Reading(state, reason, fingerprint, *rest)
