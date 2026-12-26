"""Distances are steps between the sounds of two words: 1 for a letter added, dropped, changed or swapped with its neighbour, .5
for a vowel, "h" or "w" and for a consonant read as a similar one."""

from __future__ import annotations

from collections import Counter
from copy import copy
from itertools import accumulate, chain
import re
import unicodedata

NOTE = ("No searched record holds the asked word as written. These are only spelled alike and may be someone or something "
        "else: open the record before you use one.")
HELP = ("If nothing is found, read near_spellings and left_out, when the answer has them, before you say that it does not exist. "
        "left_out counts what this call's own scope and filters hid: repeat the call with the arguments in with and without "
        "those in without.")
PLACES = 3

_WORD = re.compile(r"[^\W_]+")
_LATIN = str.maketrans("ıəøłđðŋħабвгґдеёєзиіїйклмнопрстуфыэ", "iaolddnhabvggdeeeziiiiklmnoprstufie", "ъь") | str.maketrans({
    "æ": "ae", "œ": "oe", "þ": "th", "ж": "zh", "х": "kh", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "sh", "ю": "iu", "я": "ia"})
_SOUNDS = (("dzh", "j"), ("sch", "s"), ("zh", "j"), ("dj", "j"), ("gh", "g"), ("kh", "h"), ("ph", "f"), ("th", "t"), ("sh", "s"),
           ("ch", "k"), ("ck", "k"), ("ee", "i"), ("oo", "u"), ("ou", "u"), ("x", "ks"), ("q", "k"), ("c", "k"), ("y", "i"))
# Other readings of a letter: "Cem" and "Jem", "Cecilia" and "Sesilia", "Orxan" and "Orhan", "Jana" and "Yana".
_READINGS = tuple((re.compile(letter), read) for letter, read in (("c(?![hk])", "j"), ("c(?=[eiy])", "s"), ("x", "h"), ("j", "y")))
_REPEATED = re.compile(r"([^\n])\1+")
_FAMILY = {letter: family[0] for family in ("aeiou", "kghj", "sz", "pb", "fvw", "td", "mn") for letter in family}
_SOFT = "aeiouhw"
_WITHOUT_SOFT = str.maketrans("", "", _SOFT)
_CONSONANT_FAMILIES = str.maketrans(_FAMILY) | _WITHOUT_SOFT
# By the length of the shorter word.
_ALLOWED = (0, 0, 0, 0, .5, 1, 1, 1, 1.5, 1.5, 2)


def stands(word: str, text: str) -> bool:
    """Whether ``word`` begins a word of the text, in any case."""
    word, text = word.casefold(), text.casefold()
    at = text.find(word)
    while at > 0 and text[at - 1].isalnum():
        at = text.find(word, at + 1)
    return at >= 0


def _composed(text):
    return text if text.isascii() else unicodedata.normalize("NFC", text)


def near_spellings(query: str, records, *, limit: int = 5) -> dict | None:
    """Words spelled like those of ``query`` that no record holds. ``records`` yields ``(what the answer shows for it, text)``."""
    held = [(place, text, _WORD.findall(text)) for place, text in ((place, _composed(text)) for place, text in records if text)]
    counts = Counter(chain.from_iterable(words for *_, words in held))
    by_word: dict[str, list[str]] = {}
    for form in counts:
        by_word.setdefault(form.casefold(), []).append(form)
    missing = [word for word in dict.fromkeys(_WORD.findall(_composed(query)))
               if word.isalpha() and not any(known.startswith(word.casefold()) for known in by_word)]
    known = [forms for forms in by_word.values() if forms[0].isalpha()]
    if not (missing and known):
        return None
    # Mostly written small, a word is no name; a capital that opens a text tells nothing.
    first = Counter(words[0] for *_, words in held if words)
    ordinary = [sum(counts[form] if form.islower() else first[form] - counts[form] for form in forms) > 0 for forms in known]
    usual = [max(forms, key=counts.get) for forms in known]
    sounds = _heard([forms[0] for forms in known])
    found = []
    for word, asked in zip(missing, _heard(missing)):
        distances = ((_distance(asked, sounds[i], ordinary[i], usual[i].isupper()), i) for i in range(len(known)))
        ranked = sorted(pair for pair in distances if pair[0] is not None)
        found += [{"asked": word, "written": usual[i], "in": _places(known[i], held)}
                  for distance, i in ranked[:limit] if distance <= ranked[0][0] + .5]
    return {"note": NOTE, "words": found} if found else None


def _places(forms, held):
    places = []
    for place, text, words in held:
        if place not in places and any(form in text and form in words for form in forms):
            places.append(copy(place))  # YAML would print a shared object as a reference
            if len(places) == PLACES:
                break
    return places


def _folded(text):
    if text.isascii():
        return text.lower()
    text = unicodedata.normalize("NFKD", unicodedata.normalize("NFC", text).casefold().translate(_LATIN))
    return "".join(char for char in text if unicodedata.category(char)[0] != "M")


def _sounded(text):
    for spelling, sound in _SOUNDS:
        text = text.replace(spelling, sound)
    return _REPEATED.sub(r"\1", text).split("\n")


def _heard(words):
    """``(folded word, {sound: steps it already costs})`` of each word; converted as one text, for speed."""
    text = "\n".join(map(_folded, words))
    spoken = zip(_sounded(text), *(_sounded(letter.sub(read, text)) for letter, read in _READINGS))
    return [(word, dict.fromkeys(others, .25) | {plain: 0}) for word, (plain, *others) in zip(text.split("\n"), spoken)]


def _distance(asked, other, ordinary, capitals):
    """Steps between two heard words, or None when they are not alike."""
    (word, sounds), (known, readings) = asked, other
    if word == known or len(word) >= 3 and known.startswith(word):
        return 0
    found = []
    for a, cost in sounds.items():
        for b, further in readings.items():
            if a == b:
                steps = .25 if len(a) >= 3 else None
            elif len(a) >= 4 and b.startswith(a) and not (ordinary or cost or further):
                steps = .5
            else:
                steps = _steps(a, b, ordinary, capitals)
            if steps is not None:
                found.append(cost + further + steps)
    return min(found, default=None)


def _steps(a, b, ordinary, capitals):
    allowed = _ALLOWED[min(len(a), len(b), 10)] - (.5 if ordinary else 0)
    if len(a) == len(b) == 4 and a[0] == b[0] and not ordinary and (
            capitals or a.translate(_WITHOUT_SOFT) == b.translate(_WITHOUT_SOFT)):
        allowed = 1
    if allowed <= 0 or abs(len(a) - len(b)) > 2 * allowed:
        return None
    # Cheap refusals that spare most words the count: a first letter is rarely wrong, but can be missing or added.
    if _FAMILY.get(a[0], a[0]) != _FAMILY.get(b[0], b[0]) and a[1] != b[0] and a[0] != b[1]:
        return None
    ours, theirs = (set(word.translate(_CONSONANT_FAMILIES)) for word in (a, b))
    if max(len(ours - theirs), len(theirs - ours)) > allowed:
        return None
    weights = [.5 if letter in _SOFT else 1 for letter in b]
    rows = [list(accumulate(weights, initial=0))]
    for i, left in enumerate(a):
        above, weight, family = rows[-1], .5 if left in _SOFT else 1, _FAMILY.get(left)
        row = [above[0] + weight]
        for j, right in enumerate(b):
            change = 0 if left == right else .5 if family and family == _FAMILY.get(right) else 1
            best = min(above[j + 1] + weight, row[j] + weights[j], above[j] + change)
            if i and j and left == b[j - 1] and right == a[i - 1]:
                best = min(best, rows[-2][j - 1] + 1)
            row.append(best)
        rows.append(row)
    return rows[-1][-1] if rows[-1][-1] <= allowed else None
