from __future__ import annotations

from contextlib import contextmanager
import functools
import json
import logging
import os
from pathlib import Path
import re
import secrets
from uuid import uuid4

from qorqut.atomic_write import atomic_write
from qorqut_agentic.util import split_frontmatter
from qorqut_operations.contracts import DomainError, utc_now
from qorqut_system import locks, private_files

from .common import CLASS_ID, compact, invalid, with_name, words

LOG = logging.getLogger(__name__)

ALPHABET = "23456789abcdefghjkmnpqrstuvwxyz"
SESSION_ID = re.compile(f"[{ALPHABET}]{{6}}")
ID_ATTEMPTS = 20
INDEX_FILE = "index.json"
FOUND_FILE = "found.json"
LOCK_FILE = "index.lock"
WORK_DIRECTORY = "work"
SESSION_FILE = "SESSION.md"
MAX_SESSION_FILE_BYTES = 65536
STATES = ("open", "working", "blocked", "waiting", "done", "cancelled")
PROVIDERS = ("claude", "codex")
ROW_FIELDS = ("id", "uuid", "class", "name", "name_by", "summary", "state", "archived", "provider", "model", "effort",
              "conversation_id", "created_at", "updated_at", "last_reply_at", "seen_at")
FOUND_FIELDS = ("id", "uuid", "client", "conversation_id", "home", "default_home", "path", "cwd", "class", "group",
                "name", "title", "first_message", "state", "archived", "model", "effort", "created_at", "updated_at",
                "last_active_at", "last_reply_at", "seen_at")
OPTIONS = {"model": "A model", "effort": "An effort"}


def is_found(row) -> bool:
    """A conversation found on disk (``found.json``), not a session Qorqbot created (``index.json``)."""
    return isinstance(row, dict) and row.keys() == set(FOUND_FIELDS)


def _matches(pattern, value):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _valid_own(row):
    return (isinstance(row, dict) and row.keys() == set(ROW_FIELDS)
            and _matches(CLASS_ID, row["class"]) and _matches(SESSION_ID, row["id"]))


def _valid_found(row):
    def every(kind, *names, optional=False):
        return all(isinstance(row[name], kind) or optional and row[name] is None for name in names)

    return (is_found(row) and _matches(SESSION_ID, row["id"]) and row["client"] in PROVIDERS and row["state"] in STATES
            and all(words(row[name]) for name in ("conversation_id", "path", "cwd", "home", "uuid"))
            and all(row[name] is None or _matches(CLASS_ID, row[name]) for name in ("class", "group"))
            and every(bool, "default_home", "archived")
            and every(str, "name", "title", "first_message", "created_at", "updated_at")
            and every(str, "model", "effort", "last_active_at", "last_reply_at", "seen_at", optional=True))


def _gone():
    return DomainError("not_found", "Session is unavailable")


def _class_id(value):
    if not _matches(CLASS_ID, value):
        raise invalid("A class id is the class folder's name: lower-case letters, digits and hyphens")
    return value


def _provider(value):
    if value not in PROVIDERS:
        raise invalid("A provider must be " + " or ".join(PROVIDERS))
    return value


def _text(value, label, optional=True):
    if value is None and optional:
        return None
    try:
        text = value.strip()
        text.encode("utf-8")
    except (AttributeError, UnicodeEncodeError):
        text = None
    if not words(text):
        raise invalid(f"{label} must be text")
    return text


def _name(value):
    if value is None or (isinstance(value, str) and not value.strip()):
        return ""
    name = _text(value, "A name")
    if any(character < " " or character == "\x7f" for character in name):
        raise invalid("A name must be one line")
    return name


def _session_fields(path):
    try:
        data = path.read_bytes()
        text = data.decode("utf-8") if len(data) <= MAX_SESSION_FILE_BYTES else ""
    except (OSError, UnicodeError):
        return None
    fields, problem = split_frontmatter(text)
    if problem is not None or fields is None:
        return None
    values = [fields.get(key) for key in ("name", "summary")]
    if not all(value is None or isinstance(value, str) for value in values):
        return None
    return text, *((value or "").strip() for value in values)


def _save(path, data, what):
    try:
        atomic_write(path, data, mode=0o600)
    except OSError:
        raise DomainError("operation_failed", f"The {what} could not be saved") from None


class SessionStore:
    """``root`` is ``<operations>/expert-agents``. Answered rows are copies of the stored ones."""

    def __init__(self, root):
        self.root = Path(root)
        self._warned = False        # a damaged found.json is logged once, not on every poll

    def list(self, include_archived=False) -> list[dict]:
        return _newest_first(self._read()["sessions"] + [
            row for row in self._found_rows() if os.path.isfile(row["path"])], include_archived)

    def own_rows(self, include_archived=False) -> list[dict]:
        return _newest_first(self._read()["sessions"], include_archived)

    def get(self, session_id) -> dict:
        return dict(self._stored(session_id, self._seen_found)[1])

    def create(self, class_id, provider, name=None, model=None, effort=None) -> dict:
        row = dict.fromkeys(ROW_FIELDS) | {
            "uuid": str(uuid4()), "class": _class_id(class_id), "summary": "", "state": "open", "archived": False,
            "provider": _provider(provider), "model": _text(model, OPTIONS["model"]),
            "effort": _text(effort, OPTIONS["effort"])}
        row["name"] = _name(name)
        row["name_by"] = "owner" if row["name"] else None
        with self._locked():
            document = self._read()
            row["id"] = _new_id(_ids(document["sessions"], self._found_rows()))
            # The folder comes first: a failure leaves an unused folder, never a row without one.
            folder = self._folder(row)
            for part in (self.root, self.root / WORK_DIRECTORY, folder.parent, folder):
                private_files.make_private_directory(part)
            text = f"---\nname: {json.dumps(row['name'], ensure_ascii=False)}\nsummary: \"\"\n---\n"
            _save(folder / SESSION_FILE, text.encode("utf-8"), "session file")
            row["created_at"] = row["updated_at"] = utc_now()
            document["sessions"].append(row)
            self._write(document)
        return dict(row)

    def rename(self, session_id, name) -> dict:
        name = _name(name)

        def named(row):
            if is_found(row):
                return {"name": name}
            self._name_file(row, name)
            return {"name": name, "name_by": "owner" if name else None}
        return self._change(session_id, named)

    def set_state(self, session_id, state) -> dict:
        if state not in STATES:
            raise invalid("A state must be one of " + ", ".join(STATES))
        return self._change(session_id, lambda row: {"state": state})

    def set_options(self, session_id, changes) -> dict:
        """``changes`` holds ``model`` and/or ``effort``; None clears one, an absent one stays."""
        unknown = sorted(set(changes) - set(OPTIONS))
        if unknown:
            raise invalid("Request fields are invalid", field_errors=dict.fromkeys(unknown, "unknown field"))
        values = {field: _text(value, OPTIONS[field]) for field, value in changes.items()}
        return self._change(session_id, lambda row: values)

    def archive(self, session_id) -> dict:
        return self._change(session_id, lambda row: {"archived": True})

    def mark_reply(self, session_id, at) -> dict:
        return self._mark(session_id, "last_reply_at", at)

    def mark_seen(self, session_id, at) -> dict:
        return self._mark(session_id, "seen_at", at)

    def _mark(self, session_id, field, at):
        stamp = _text(at, "A timestamp", optional=False)
        return self._change(session_id, lambda row: {field: stamp})

    def set_group(self, session_id, class_id) -> dict:
        """Move a found conversation that is in no class folder to a loaded class, or out of it with None."""
        from .classes import CLASS_FILE, LOADED_CLASSES
        target = None if class_id is None else _class_id(class_id)

        def moved(row):
            if not is_found(row):
                raise invalid("Only a conversation found on disk can be moved to a class")
            if row["class"] is not None:
                raise invalid("This session is in its class's folder already")
            if target is not None and not (self.root / LOADED_CLASSES / target / CLASS_FILE).is_file():
                raise invalid(f"The class {target} is not loaded")
            return {"group": target}
        return self._change(session_id, moved)

    def set_conversation(self, session_id, provider, conversation_id) -> dict:
        provider, conversation = _provider(provider), _text(conversation_id, "A conversation id")

        def held(row):
            if is_found(row):
                raise _gone()
            if row["provider"] != provider:
                raise invalid("The client is fixed for the session")
            return {"conversation_id": conversation}
        return self._change(session_id, held)

    def sync_session_file(self, session_id) -> dict:
        """Take the file's summary, and its name while the owner has given none; the owner's name is written back."""
        def told(row):
            fields = None if is_found(row) else _session_fields(self._folder(row) / SESSION_FILE)
            if fields is None:
                return {}
            _, name, summary = fields
            values = {"summary": summary}
            if row["name_by"] == "owner":
                self._name_file(row, row["name"])
            elif name and name != row["name"]:
                values.update(name=name, name_by="self")
            return values
        return self._change(session_id, told)

    def work_folder(self, session_id) -> Path:
        return self._folder(self._stored(session_id, self._seen_found)[1])

    def adopt(self, conversations) -> int:
        """Add a row for each scanned conversation no session holds, refresh the known ones; how many were added."""
        from .found import work_class
        added = 0
        with self._locked():
            sessions, found = self._read()["sessions"], self._read_found()
            rows, owned, now, changed = found["conversations"], _owned(self.root, sessions), utc_now(), False
            taken = _ids(sessions, rows)
            known = {(row["client"], row["conversation_id"]): row for row in reversed(rows)}
            class_of = functools.cache(lambda cwd: work_class(cwd, self.root))    # many conversations share one folder
            for item in conversations or ():
                if (not all(words(getattr(item, name, None)) for name in ("conversation_id", "path", "cwd"))
                        or getattr(item, "client", None) not in PROVIDERS or item.conversation_id in owned):
                    continue
                values = {"home": item.home, "default_home": bool(item.default_home), "path": item.path, "cwd": item.cwd,
                          "class": class_of(item.cwd), "title": item.title or "",
                          "first_message": item.first_message, "last_active_at": item.last_active_at}
                key = item.client, item.conversation_id
                row = known.get(key)
                if row is None:
                    known[key] = row = dict.fromkeys(FOUND_FIELDS) | {
                        "id": _new_id(taken), "uuid": str(uuid4()), "client": item.client,
                        "conversation_id": item.conversation_id, "name": "", "state": "open", "archived": False,
                        "created_at": now}
                    taken.add(row["id"])
                    rows.append(row)
                    added += 1
                if any(row[field] != value for field, value in values.items()):
                    row.update(values, updated_at=now)
                    changed = True
            if changed:
                self._write(found)
        return added

    def _change(self, session_id, change):
        """Store the values ``change(row)`` answers for the row with this id; nothing is written when none differs."""
        with self._locked():
            document, row = self._stored(session_id)
            values = change(row)
            if any(row[field] != value for field, value in values.items()):
                row.update(values, updated_at=utc_now())
                self._write(document)
            return dict(row)

    def _stored(self, session_id, read_found=None):
        """The row and its document. ``read_found`` is ``_seen_found`` for a caller that only reads."""
        for read, key in ((self._read, "sessions"), (read_found or self._read_found, "conversations")):
            document = read()
            for row in document[key]:
                if row["id"] == session_id:
                    return document, row
        raise _gone()

    def _folder(self, row):
        return Path(row["cwd"]) if is_found(row) else self.root / WORK_DIRECTORY / row["class"] / row["id"]

    def _name_file(self, row, name):
        path = self._folder(row) / SESSION_FILE
        fields = _session_fields(path)
        text = with_name(fields[0], name) if fields and fields[1] != name else None
        if text is not None:
            _save(path, text.encode("utf-8"), "session file")

    @contextmanager
    def _locked(self):
        private_files.make_private_directory(self.root, parents=True)
        with locks.lock(self.root, LOCK_FILE):
            yield

    def _read(self) -> dict:
        document, problem = self._load(INDEX_FILE, "sessions", _valid_own)
        if problem:
            raise DomainError("operation_failed", "The expert agent session index " + problem)
        return document

    def _read_found(self):
        """One that cannot be read is an error, so that nothing is ever written over rows that were not read."""
        document, problem = self._load(FOUND_FILE, "conversations", _valid_found)
        if problem:
            raise DomainError("operation_failed", "The file of the conversations found on disk " + problem)
        return document

    def _found_rows(self) -> list:
        """For a caller that only reads: a file that cannot be read is logged once and gives no rows."""
        try:
            rows = self._read_found()["conversations"]
        except DomainError as error:
            if not self._warned:
                self._warned = True
                LOG.warning("%s; the sessions Qorqbot created are listed without it, and it is left as it is", error.message)
            return []
        self._warned = False
        return rows

    def _seen_found(self):
        return {"conversations": self._found_rows()}

    def _load(self, name, key, valid):
        """The document and what is wrong with it: "" or None (no file) for nothing."""
        empty = {"schema_version": 1, key: []}
        try:
            document = json.loads((self.root / name).read_bytes())
        except FileNotFoundError:
            return empty, None
        except OSError:
            return empty, "could not be read"
        except (ValueError, RecursionError):
            return empty, "is not valid"
        if (isinstance(document, dict) and document.keys() == empty.keys() and type(document["schema_version"]) is int
                and document["schema_version"] == 1 and isinstance(document[key], list) and all(map(valid, document[key]))):
            return document, ""
        return empty, "has an unrecognized shape"

    def _write(self, document):
        if "sessions" in document:
            _save(self.root / INDEX_FILE, compact(document), "expert agent session index")
        else:
            _save(self.root / FOUND_FILE, compact(document), "conversations found on disk")


def _ids(*lists):
    return {row["id"] for rows in lists for row in rows}


def _new_id(taken):
    for _ in range(ID_ATTEMPTS):
        drawn = "".join(secrets.choice(ALPHABET) for _ in range(6))
        if drawn not in taken:
            return drawn
    raise DomainError("operation_unavailable", "No free session id was found; try again", retryable=True)


def _newest_first(rows, include_archived):
    return [dict(row) for row in sorted(rows, key=lambda row: (row["updated_at"], row["created_at"], row["id"]),
                                        reverse=True) if include_archived or not row["archived"]]


def _owned(root, rows):
    """The conversations of own sessions: a new session's id is in its host's record before a tick writes it to the row."""
    from qorqut.managed_runtime import state as layout
    owned = {row["conversation_id"] for row in rows if words(row["conversation_id"])}
    for row in rows:
        record = layout.read_json(root.parent / ".runtime" / "expert-agents" / str(row["uuid"] or "") / "host.json")
        if isinstance(record, dict) and words(record.get("session_id")):
            owned.add(record["session_id"])
    return owned
