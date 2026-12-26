"""The short passage of a long text that shows where a search found its words."""
from __future__ import annotations


def position(folded, word):
    """Where ``word`` first begins a word of the case-folded text, or -1: at the start, or after anything that is not a
    letter or a digit (a space, a hyphen, the underscore of a variable name)."""
    found = folded.find(word)
    while found > 0 and folded[found - 1].isalnum():
        found = folded.find(word, found + 1)
    return found


def excerpt(text, words, width):
    """About ``width`` characters of ``text`` on one line, around the first of the case-folded ``words`` found in it: at the
    start of a word when one is, else inside a word."""
    flat = " ".join((text or "").split())
    if len(flat) <= width:
        return flat
    folded = flat.casefold()
    found = ([place for place in (position(folded, word) for word in words) if place >= 0]
             or [place for place in (folded.find(word) for word in words) if place >= 0])
    first = min(found, default=0)
    if first and len(folded) != len(flat):
        # Some characters fold to two, so a place in the folded text is further on than the same place in the text.
        first = [index for index, character in enumerate(flat) for _ in character.casefold()][first]
    begin = min(max(0, first - width // 4), len(flat) - width)
    return ("…" if begin else "") + flat[begin:begin + width] + ("…" if begin + width < len(flat) else "")
