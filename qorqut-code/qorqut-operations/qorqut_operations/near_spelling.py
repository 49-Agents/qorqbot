"""Words spelled alike, for a search that finds nothing under the spelling it was given.

A search keeps its own rule for what matches. When no record holds a word of the query, ``near_spellings`` names the words
of the searched records that are written or sound alike ("Cagla" for "Çağla", "Katya" for "Катя", "Steven" for "Stephen")
and where they stand. They are offered, never returned as matches: two people can have names one letter apart,
so the reader checks the record before using it. A word with a digit in it is never compared, since another number is
another thing.

How far apart two words are is counted in steps between their sounds: one for a letter added, dropped, changed or swapped
with its neighbour, half for a vowel, an "h" or a "w", and half for a consonant read as a similar one ("Gasan", "Hasan").
Longer words may be further apart. A word the records mostly write in lower case is an ordinary word rather than a name
and must be closer, or a search for "Reid" would be answered with "read". Four letters are few, so two such words are
alike at a whole step only when both have four, the first is the same, and either their consonants are the same or the
records write the other one in capitals, as an abbreviation. A name also counts when its sound begins with the asked one
("Alex", "Aleksandra").
"""
from __future__ import annotations

from collections import Counter
from copy import copy
from itertools import chain
import re
import unicodedata

NOTE = ("No searched record holds the asked word as written. These are only spelled alike and may be someone or something "
        "else: open the record before you use one.")
# What the description of a searching tool says about a search that finds nothing.
HELP = ("If nothing is found, read near_spellings and left_out, when the answer has them, before you say that it does not exist. "
        "left_out counts what this call's own scope and filters hid: repeat the call with the arguments in with and without "
        "those in without.")
LIMIT = 5
PLACES = 3

_WORD = re.compile(r"[^\W_]+")
_LETTERS = str.maketrans({
    "ı": "i", "ə": "a", "æ": "ae", "ø": "o", "œ": "oe", "ł": "l", "đ": "d", "ð": "d", "þ": "th", "ŋ": "n", "ħ": "h",
    "а": "a", "б": "b", "в": "v", "г": "g", "ґ": "g", "д": "d", "е": "e", "ё": "e", "є": "e", "ж": "zh", "з": "z", "и": "i",
    "і": "i", "ї": "i", "й": "i", "к": "k", "л": "l", "м": "m", "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t",
    "у": "u", "ф": "f", "х": "kh", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "sh", "ъ": "", "ы": "i", "ь": "", "э": "e",
    "ю": "iu", "я": "ia"})
# Different spellings of one sound, longest first.
_SOUNDS = (("dzh", "j"), ("sch", "s"), ("zh", "j"), ("dj", "j"), ("gh", "g"), ("kh", "h"), ("ph", "f"), ("th", "t"),
           ("sh", "s"), ("ch", "k"), ("ck", "k"), ("ee", "i"), ("oo", "u"), ("ou", "u"), ("x", "ks"), ("q", "k"),
           ("c", "k"), ("y", "i"))
# Letters another language reads differently: "Cem" and "Jem", "Cecilia" and "Sesilia", "Orxan" and "Orhan", "Jana" and "Yana".
_READINGS = ((re.compile("c(?![hk])"), "j"), (re.compile("c(?=[eiy])"), "s"), (re.compile("x"), "h"), (re.compile("j"), "y"))
_DOUBLED = re.compile(r"([^\n])\1+")
_ALIKE = {letter: group[0] for group in ("aeiou", "kghj", "sz", "pb", "fvw", "td", "mn") for letter in group}
_SOFT = frozenset("aeiouhw")
_BONES = str.maketrans(dict.fromkeys(_SOFT, ""))
_CONSONANTS = str.maketrans({**_ALIKE, **dict.fromkeys(_SOFT, "")})
# The steps allowed by the letters of the shorter word. Under four letters only the same sound will do.
_ALLOWED = (0, 0, 0, 0, .5, 1, 1, 1, 1.5, 1.5, 2)
# Words this much further away than the closest one are left out: they only hide it.
_BEHIND = .5


def fold(text: str) -> str:
    """The text in plain lower-case Latin letters: no case, no accents, Cyrillic written out."""
    if text.isascii():
        return text.lower()
    plain = unicodedata.normalize("NFKD", unicodedata.normalize("NFC", text).casefold().translate(_LETTERS))
    return "".join(char for char in plain if not unicodedata.category(char).startswith("M"))


def stands(word: str, text: str) -> bool:
    """Whether ``word`` begins a word of the text, whatever its case: "mail" in "Mail review", not in "Fastmail"."""
    folded, word = text.casefold(), word.casefold()
    found = folded.find(word)
    while found > 0 and folded[found - 1].isalnum():
        found = folded.find(word, found + 1)
    return found >= 0


def near_spellings(query: str, records, *, limit: int = LIMIT) -> dict | None:
    """The words of ``records`` spelled like the words of ``query`` that none of them holds, or ``None`` when there are none.

    ``records`` yields ``(place, text)``: ``place`` is what the answer shows for the record, such as its id and title.
    The closest words come first; equally close words keep the order of the records."""
    asked = [word for word in dict.fromkeys(_WORD.findall(_composed(query))) if word.isalpha()]
    texts = [(place, _composed(text)) for place, text in records if text]
    words = [_WORD.findall(text) for _, text in texts]
    counts = Counter(chain.from_iterable(words))
    spellings: dict[str, list[str]] = {}
    for word in counts:
        spellings.setdefault(word.casefold(), []).append(word)
    missing = [word for word in asked if not any(other.startswith(word.casefold()) for other in spellings)]
    written = [forms for forms in spellings.values() if forms[0].isalpha()]
    if not missing or not written:
        return None
    # A capital at the start of a text says nothing about the word.
    opening = Counter(held[0] for held in words if held)
    ordinary = [sum(counts[form] if form.islower() else opening[form] - counts[form] for form in forms) > 0
                for forms in written]
    capitals = [max(forms, key=counts.get).isupper() for forms in written]
    candidates = _heard([forms[0] for forms in written])
    found = []
    for word, heard in zip(missing, _heard(missing)):
        ranked = sorted((apart, order) for order, other in enumerate(candidates)
                        if (apart := _apart(heard, other, ordinary[order], capitals[order])) is not None)
        for apart, order in ranked[:limit]:
            if apart <= ranked[0][0] + _BEHIND:
                forms = written[order]
                found.append({"asked": word, "written": max(forms, key=counts.get), "in": _places(forms, texts, words)})
    return {"note": NOTE, "words": found} if found else None


def _composed(text):
    """The text with every accent inside its letter, so that a word written with separate accents stays one word."""
    return text if text.isascii() else unicodedata.normalize("NFC", text)


def _places(forms, texts, words):
    """Where a word stands. Each word gets its own copy, since YAML prints an object used twice as a reference."""
    places = []
    for (place, text), held in zip(texts, words):
        if any(form in text and form in held for form in forms) and place not in places:
            places.append(copy(place))
            if len(places) == PLACES:
                break
    return places


def _heard(words):
    """``(folded, readings)`` of each word; a reading is ``(steps it already costs, sound)``. All words are read in one text."""
    text = "\n".join(map(fold, words))
    sounds = [_sound(text).split("\n")] + [_sound(letter.sub(other, text)).split("\n") for letter, other in _READINGS]
    return [(folded, [(0, first)] + [(.25, sound) for sound in dict.fromkeys(others) if sound != first])
            for folded, first, *others in zip(text.split("\n"), *sounds)]


def _sound(text):
    for spelled, spoken in _SOUNDS:
        text = text.replace(spelled, spoken)
    return _DOUBLED.sub(r"\1", text)


def _apart(asked, other, ordinary, capitals) -> float | None:
    """How many steps lie between two words, 0 when only case, accents or alphabet differ; ``None`` when they are not alike."""
    if asked[0] == other[0] or len(asked[0]) >= 3 and other[0].startswith(asked[0]):
        return 0
    closest = None
    for start, a in asked[1]:
        for further, b in other[1]:
            if a == b:
                steps = .25 if len(a) >= 3 else None
            elif len(a) >= 4 and b.startswith(a) and not (ordinary or start or further):
                steps = .5
            else:
                steps = _steps(a, b, ordinary, capitals)
            if steps is not None and (closest is None or start + further + steps < closest):
                closest = start + further + steps
    return closest


def _steps(a, b, ordinary, capitals) -> float | None:
    """The steps from one sound to another, or ``None`` when there are more than words of this length may have."""
    allowed = _ALLOWED[min(len(a), len(b), 10)] - (.5 if ordinary else 0)
    if len(a) == len(b) == 4 and a[0] == b[0] and not ordinary and (
            capitals or a.translate(_BONES) == b.translate(_BONES)):
        allowed = 1
    if allowed <= 0 or abs(len(a) - len(b)) > 2 * allowed:
        return None
    # A first letter is rarely wrong, but it can be missing or added. This and the consonants spare most words the count.
    if _ALIKE.get(a[0], a[0]) != _ALIKE.get(b[0], b[0]) and a[1] != b[0] and a[0] != b[1]:
        return None
    bones, others = set(a.translate(_CONSONANTS)), set(b.translate(_CONSONANTS))
    if len(bones - others) > allowed or len(others - bones) > allowed:
        return None
    before, last = [], [0]
    for right in b:
        last.append(last[-1] + (.5 if right in _SOFT else 1))
    for i, left in enumerate(a, 1):
        drop, group = .5 if left in _SOFT else 1, _ALIKE.get(left)
        row = [last[0] + drop]
        for j, right in enumerate(b, 1):
            change = 0 if left == right else .5 if group and group == _ALIKE.get(right) else 1
            steps = min(last[j] + drop, row[j - 1] + (.5 if right in _SOFT else 1), last[j - 1] + change)
            if i > 1 and j > 1 and left == b[j - 2] and a[i - 2] == right:
                steps = min(steps, before[j - 2] + 1)
            row.append(steps)
        before, last = last, row
    return last[-1] if last[-1] <= allowed else None
