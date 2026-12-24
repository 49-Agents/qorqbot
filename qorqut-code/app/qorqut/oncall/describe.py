"""What a proposed action is about, in a few words, from the Signoff's own preview.

Action Signoffs share a few titles ("Send email"), so a title alone does not say which one is meant. The preview the card
shows is read by field name, with no list of operations: who it goes to, what it is, its words, its attachments and what
it changes. A card that carries its call as JSON (``operation``, ``arguments``) has that call's fields read the same way,
also those still readable when the JSON was cut. Ids, hashes, internal rows and the values the card hides are left out.
When only labels are left, the operation is said in words.
"""

import json
import re

LIMIT = 400
WORDS_SHOWN = 120
SHORT = 60  # a changed value this short is said old and new

# The two rules of the card (dashboard/js/signoffs.js) for values it hides and keys that mean nothing to a person.
HIDDEN = re.compile(r"pass(word|wd|phrase|code)|secret|credential|private[_-]?key|authorization|"
                    r"(access|refresh|auth|api|bearer|session)[_-]?(token|key)|(^|[_-])tokens?$|content_base64|"
                    r"attachment[_-]?bytes|(^|[_-])bytes$", re.IGNORECASE)
INTERNAL = re.compile(r"(^|[_-])(hash|digest|sha256|sha512|revision|etag|idempotency[_-]?key|request[_-]?id|principal[_-]?id|"
                      r"nonce|timestamp|generation|sequence)s?($|[_-])|"
                      r"(^|[_-])(created|updated|applied|decided|deleted|last_attempt|first_seen|last_seen)_at$|"
                      r"(^|_)ids?(_json)?$|_json$|^(id|created_by)$", re.IGNORECASE)
INTERNAL_ROWS = {"relationships", "jobs"}

WHO = (("to", "to "), ("cc", "cc "), ("bcc", "bcc "), ("chat_name", "to "), ("conversation_name", "to "),
       ("people_invited", "inviting "), ("class_title", "class "))
ELSE_ID = {"chat_name": "chat_id", "conversation_name": "conversation_id"}  # for a name the service does not know
WHAT = (("subject", "subject "), ("title", ""), ("item_title", ""), ("name", ""), ("task", "task "),
        ("file_name", "file "), ("extension", "extension "), ("when", "when "), ("what_changes", "changes: "), ("summary", ""))
WORDS = ("confirmation_text", "text", "body", "message", "caption", "brief", "description", "instructions")
QUOTED = {"subject", "title", "item_title", "name", "task", "file_name", "summary"}
ID_LIKE = re.compile(r"[0-9a-f]{8}-[0-9a-f-]{27}|[0-9a-f]{24,}")
CUT = " … (cut to fit)"  # how a card ends a JSON call it could not show whole
KEY = re.compile(r'[{,]\s*"((?:[^"\\]|\\.)*)"\s*:\s*')


class _Cut(str):
    """The readable start of a value the card cut off."""


def about(preview, operation="") -> str:
    """At most ``LIMIT`` characters about this preview, or "" when it says nothing beyond its title."""
    if not isinstance(preview, dict):
        return ""
    said = "; ".join(dict.fromkeys(text for text, _ in _changes(preview) if text))
    if not said:
        # A label alone, such as "Paper operation", does not say what is approved.
        said = ", ".join(filter(None, ((operation or "").replace("_", " "), _labels(preview))))
    return said if len(said) <= LIMIT else said[:LIMIT - 1].rstrip() + "…"


def names_it(preview) -> bool:
    """Whether what ``about`` says names a person, words or a thing, and not only an operation or a kind of record."""
    if not isinstance(preview, dict):
        return False
    said = [names for text, names in _changes(preview) if text]
    return any(said) if said else any(map(_thing, _resources(preview)))


def _changes(preview):
    """What each changed record or call says, and whether it names something."""
    for change in preview.get("changes") or ():
        if isinstance(change, dict) and _row_type(change.get("resource")) not in INTERNAL_ROWS:
            yield _text_change(change) if change.get("kind") == "text" else _fields(change)


def about_signoffs(connection, ids) -> dict:
    """``about`` for those of these Signoffs that are actions, by id. Questions and reports keep their own titles."""
    return {row[0]: about(json.loads(row[1]), row[2]) for row in connection.execute(
        "SELECT id,preview_json,operation_name FROM signoffs "
        "WHERE category<>'input_request' AND id IN (SELECT value FROM json_each(?))", (json.dumps(list(ids)),))}


def _fields(change) -> tuple[str, bool]:
    """One changed record or call: its fields by name."""
    fields = {}
    for field in change.get("fields") or ():
        if not isinstance(field, dict) or field.get("before") == field.get("after"):
            continue
        path = ".".join(part for part in str(field.get("path") or "").split(".") if part and not part.isdigit())
        fields[path] = (field.get("before"), field.get("after"))
    # A removed record lists what it was, with nothing after; a changed one has something before.
    removed = "id" in fields and fields["id"][1] is None
    existing = not removed and any(before is not None for before, _ in fields.values())
    call = fields.get("arguments", (None, None))[1]
    if "operation" in fields and isinstance(call, str):
        fields.update({name: (None, value) for name, value in _call(call).items() if name not in fields})
    values = {path: before if removed else after for path, (before, after) in fields.items()
              if not any(INTERNAL.search(part) or HIDDEN.search(part) for part in path.split("."))}
    changed = {path: fields[path] for path in values
               if existing and all(value is None or _short(value) for value in fields[path])}
    said, named, worded = [], False, False
    for name, lead in WHO:
        value = _value(values.get(name)) if name not in changed else ""
        if name in ELSE_ID and not value:
            value = _value((fields.get(ELSE_ID[name]) or (None, None))[1])
        if value:
            said.append(lead + value)
            named = True
    for name, lead in WHAT:
        value = _value(values.get(name)) if name not in changed else ""
        if not value:
            continue
        if name == "extension" and _value(values.get("version")):
            value = f"{value} {_value(values['version'])}"
        said.append(lead + (f"“{value}”" if name in QUOTED else value))
        named = True
    for name in WORDS:
        words = values.get(name)
        if name not in changed and isinstance(words, str) and words.strip():
            said.append(_words(words))
            worded = True
            break
    attachments = values.get("attachments")
    if isinstance(attachments, list) and attachments:
        said.append("1 attachment" if len(attachments) == 1 else f"{len(attachments)} attachments")
    said += [f"{path.replace('_', ' ')} from {_old_or_new(before)} to {_old_or_new(after)}"
             for path, (before, after) in changed.items()]
    # Without a name among the fields, say which record it is.
    label = _label(change.get("resource"))
    if said and not named and label:
        said.insert(0, f"“{label}”")
    names = named or worded or bool(changed) or _thing(change.get("resource"))
    return ("removes " if removed and said else "") + ", ".join(said), names


def _call(text) -> dict:
    """The fields of a call written as JSON; of a cut one, those still readable."""
    try:
        found = json.loads(text)
    except ValueError:
        return _before_the_cut(text.removesuffix(CUT))
    return found if isinstance(found, dict) else {}


def _before_the_cut(text) -> dict:
    """The complete fields of an unfinished JSON object, and the start of a string the cut fell in."""
    decoder, found, at = json.JSONDecoder(), {}, 0
    while key := KEY.match(text, at):
        try:
            value, at = decoder.raw_decode(text, key.end())
        except ValueError:
            start = _string_start(text[key.end():])
            if start:
                found[key[1]] = start
            break
        if type(value) in (int, float) and not text[at:].lstrip().startswith((",", "}")):
            break  # a number the cut fell in reads as a shorter one
        found[key[1]] = value
    return found


def _string_start(text):
    """What can be read of a string that has no end."""
    if not text.startswith('"'):
        return None
    for end in range(len(text), max(len(text) - 6, 0), -1):  # the cut can fall inside an escape such as \u0007
        try:
            return _Cut(json.loads(text[:end] + '"'))
        except ValueError:
            continue
    return None


def _text_change(change) -> tuple[str, bool]:
    before, after, label = change.get("before"), change.get("after"), _label(change.get("resource"))
    if isinstance(after, str) and after.strip():
        return (f"“{label}”: " if label else "") + _words(after), True
    return (f"removes “{label}”" if before and label else ""), _thing(change.get("resource"))


def _words(text) -> str:
    cut = isinstance(text, _Cut)
    text = " ".join(text.split())
    if cut:
        return f"“{text[:WORDS_SHOWN].rstrip()}…”"  # how long it is in full is not known
    if len(text) <= WORDS_SHOWN:
        return f"“{text}”"
    return f"“{text[:WORDS_SHOWN].rstrip()}…” ({len(text):,} characters)"


def _value(value) -> str:
    """A name, a list of names or a plain value, as words."""
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, str):
        text = " ".join(value.split())
        return "" if text == "(not available)" else text if len(text) <= WORDS_SHOWN else text[:WORDS_SHOWN].rstrip() + "…"
    if isinstance(value, list):
        return ", ".join(said for said in map(_value, value) if said)
    if isinstance(value, dict):
        return next((said for key in ("name", "title", "email", "address") if (said := _value(value.get(key)))), "")
    return ""


def _short(value) -> bool:
    """Whether an old or new value of a change can be said as it is."""
    if isinstance(value, str):
        return len(value) <= SHORT
    if isinstance(value, list):
        return all(isinstance(item, str) for item in value) and len(", ".join(value)) <= SHORT
    return isinstance(value, (bool, int, float))


def _old_or_new(value) -> str:
    said = _value(value)
    return f"“{said}”" if isinstance(value, str) else said or "nothing"


def _row_type(resource):
    return resource.get("resource_type") if isinstance(resource, dict) else None


def _label(resource) -> str:
    """A resource's label when it is something a person can read, not its own id."""
    if not isinstance(resource, dict):
        return ""
    label = str(resource.get("label") or "").strip()
    if label == str(resource.get("resource_id")) or ID_LIKE.fullmatch(label):
        return ""
    return label


def _thing(resource) -> bool:
    """Whether a label is more than the name of its kind, as "Paper operation" and "Rule" are."""
    label = _label(resource)
    if not label:
        return False
    words = lambda text: [word.rstrip("s") for word in re.split(r"[\s_]+", text.lower())]
    said = words(label)
    return words(str(_row_type(resource) or ""))[-len(said):] != said


def _resources(preview) -> list:
    found = list(preview.get("resources") or ()) + [change.get("resource") for change in preview.get("changes") or ()
                                                    if isinstance(change, dict)]
    return [resource for resource in found if _row_type(resource) not in INTERNAL_ROWS]


def _labels(preview) -> str:
    """What is left when no field says anything: the readable names of what is touched."""
    names = map(_label, _resources(preview))
    return ", ".join(f"“{name}”" for name in dict.fromkeys(names) if name)
