"""Expert agent sessions: the installation's session index and each session's work folder.

An expert session is a standalone client session beside Qorqbot's own agents. It is not registered: it has no profile,
task, credential or context of its own, and nothing here is written to the operational database. The store keeps one
private index file and one folder per session, both under ``<operations>/expert-agents``:

* ``index.json`` -- one row per session, written by this store only, under a cross-process lock, at mode 0600;
* ``work/<class id>/<session id>/`` -- the session's work folder, which is the client's working directory.

A row holds ``id``, ``uuid`` (the runtime's internal identity), ``class``, ``name``, ``name_by`` (``owner``, ``self``
or null), ``summary``, ``state``, ``archived``, ``provider``, ``model``, ``effort``, ``conversation_id``,
``created_at``, ``updated_at``, ``last_reply_at`` and ``seen_at``. Every change to a row sets its ``updated_at``; a
call that changes nothing writes nothing.

An id is six characters from the alphabet Qorqbot's short record ids use, drawn with ``secrets`` and unique against
every row in the index, archived rows included. The alphabet leaves out the lookalikes ``0``, ``o``, ``1``, ``l`` and
``i``; nothing of Qorqbot's own id pool is read or extended.

``SESSION.md`` at the top of the work folder is the model's: it holds ``name`` and ``summary`` in front matter, and
``sync_session_file`` takes its summary always and its name only while the owner has not named the session and the
file gives one. Once he has named it, his name wins and the file's line is rewritten from it, so a name the model
gives afterwards is kept nowhere. A session file that is missing or unreadable changes nothing and is not an error.

``archive`` only sets the row's flag; the folder and everything in it is left as it is. A session is unread while
``last_reply_at`` is set and later than ``seen_at``.
"""

from __future__ import annotations

from contextlib import contextmanager
import json
from pathlib import Path
import re
import secrets
from uuid import uuid4

from qorqut.atomic_write import atomic_write
from qorqut_agentic.util import split_frontmatter
from qorqut_operations.contracts import DomainError, utc_now
from qorqut_system import locks, private_files

# The alphabet and length of Qorqbot's short record ids, copied; the store keeps its own pool.
ALPHABET = "23456789abcdefghjkmnpqrstuvwxyz"
ID_LENGTH = 6
ID_ATTEMPTS = 20
SCHEMA_VERSION = 1
INDEX_FILE = "index.json"
LOCK_FILE = "index.lock"
WORK_DIRECTORY = "work"
SESSION_FILE = "SESSION.md"
MAX_SESSION_FILE_BYTES = 65536
# The task ball's states minus the one the screen derives from the session's runtime.
STATES = ("open", "working", "blocked", "waiting", "done", "cancelled")
# The client chosen at "New chat", fixed for the session once it is created.
PROVIDERS = ("claude", "codex")
# A class id is the class folder's name, as the class loader validates it.
CLASS_ID = re.compile(r"[a-z][a-z0-9-]{0,62}")
ROW_FIELDS = ("id", "uuid", "class", "name", "name_by", "summary", "state", "archived", "provider", "model", "effort",
              "conversation_id", "created_at", "updated_at", "last_reply_at", "seen_at")
# What the owner may change of a session's launch without changing its client: the model and the effort.
OPTION_FIELDS = ("model", "effort")


def unread(row) -> bool:
    """True when the session wrote a reply the owner has not seen yet."""
    return row["last_reply_at"] is not None and (row["seen_at"] is None or row["last_reply_at"] > row["seen_at"])


def _find(rows, session_id) -> dict:
    """The stored row of one session; an unknown id is ``not_found``."""
    for row in rows:
        if row["id"] == session_id:
            return row
    raise DomainError("not_found", "Session is unavailable")


def _valid_row(row) -> bool:
    """The stored row's shape, including the two values a work-folder path is built from."""
    return (isinstance(row, dict) and set(row) == set(ROW_FIELDS)
            and isinstance(row["class"], str) and CLASS_ID.fullmatch(row["class"]) is not None
            and isinstance(row["id"], str) and len(row["id"]) == ID_LENGTH and set(row["id"]) <= set(ALPHABET))


def _new_id(taken) -> str:
    """A free session id, drawn at most ``ID_ATTEMPTS`` times against every row in the index."""
    for _ in range(ID_ATTEMPTS):
        candidate = "".join(secrets.choice(ALPHABET) for _ in range(ID_LENGTH))
        if candidate not in taken:
            return candidate
    raise DomainError("operation_unavailable", "No free session id was found; try again", retryable=True)


def _class_id(value) -> str:
    if not isinstance(value, str) or CLASS_ID.fullmatch(value) is None:
        raise DomainError("validation_error",
                          "A class id is the class folder's name: lower-case letters, digits and hyphens")
    return value


def _provider(value) -> str:
    if not isinstance(value, str) or value not in PROVIDERS:
        raise DomainError("validation_error", "A provider must be " + " or ".join(PROVIDERS))
    return value


def _text(value, label):
    """One non-empty line of text, trimmed, or None when it was left out."""
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise DomainError("validation_error", f"{label} must be text")
    text = value.strip()
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        raise DomainError("validation_error", f"{label} must be text") from None
    return text


def _name(value):
    """The owner's name for a session: trimmed, one line, and None when it is empty."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    name = _text(value, "A name")
    if any(character < " " or character == "\x7f" for character in name):
        raise DomainError("validation_error", "A name must be one line")
    return name


def _stamp(value) -> str:
    if not isinstance(value, str) or not value.strip():
        raise DomainError("validation_error", "A timestamp must be text")
    return value.strip()


def _scalar(value: str) -> str:
    """One YAML value on one line, quoted exactly as written: a name therefore round-trips unchanged."""
    return json.dumps(value, ensure_ascii=False)


def _session_text(name, summary) -> str:
    """A fresh ``SESSION.md``: the two fields in front matter and no body."""
    return "---\nname: " + _scalar(name) + "\nsummary: " + _scalar(summary) + "\n---\n"


def _named_text(text, name):
    """The session file's text with only its front matter ``name`` line set; None when it has no front matter block."""
    lines = text.splitlines(keepends=True)
    if not lines or lines[0].rstrip("\r\n") != "---":
        return None
    closing = next((index for index in range(1, len(lines)) if lines[index].rstrip("\r\n") in ("---", "...")), None)
    if closing is None:
        return None
    value = _scalar(name)
    for index in range(1, closing):
        if lines[index].startswith("name:"):
            lines[index] = "name: " + value + ("\n" if lines[index].endswith("\n") else "")
            return "".join(lines)
    lines.insert(closing, "name: " + value + "\n")
    return "".join(lines)


def _session_fields(path):
    """``(text, name, summary)`` of a usable ``SESSION.md``, or None when it is missing, too large or unreadable."""
    try:
        data = path.read_bytes()
    except OSError:
        return None
    if len(data) > MAX_SESSION_FILE_BYTES:
        return None
    try:
        text = data.decode("utf-8")
    except UnicodeError:
        return None
    fields, problem = split_frontmatter(text)
    if problem is not None or fields is None:
        return None
    for key in ("name", "summary"):
        if fields.get(key) is not None and not isinstance(fields[key], str):
            return None
    return text, (fields.get("name") or "").strip(), (fields.get("summary") or "").strip()


def _write_session_file(path, text) -> None:
    try:
        atomic_write(path, text.encode("utf-8"), mode=0o600)
    except OSError:
        raise DomainError("operation_failed", "The session file could not be saved") from None


class SessionStore:
    """One installation's expert agent sessions, kept in ``root`` (``<operations>/expert-agents``)."""

    def __init__(self, root):
        self.root = Path(root)

    def list(self, include_archived=False) -> list[dict]:
        """Every session's row, archived ones left out unless asked for, the most recently changed first."""
        rows = self._read()["sessions"]
        if not include_archived:
            rows = [row for row in rows if not row["archived"]]
        return [dict(row) for row in sorted(rows, key=lambda row: (row["updated_at"], row["created_at"], row["id"]),
                                            reverse=True)]

    def get(self, session_id) -> dict:
        """One session's row; an unknown id is ``not_found``."""
        return dict(_find(self._read()["sessions"], session_id))

    def create(self, class_id, provider, name=None, model=None, effort=None) -> dict:
        """A new session of one class: its row, its work folder and a fresh ``SESSION.md``."""
        row = {
            "id": None,
            "uuid": str(uuid4()),
            "class": _class_id(class_id),
            "name": "",
            "name_by": None,
            "summary": "",
            "state": "open",
            "archived": False,
            "provider": _provider(provider),
            "model": _text(model, "A model"),
            "effort": _text(effort, "An effort"),
            "conversation_id": None,
            "created_at": None,
            "updated_at": None,
            "last_reply_at": None,
            "seen_at": None,
        }
        owner = _name(name)
        row["name"], row["name_by"] = owner or "", "owner" if owner else None
        with self._locked():
            document = self._read()
            row["id"] = _new_id({stored["id"] for stored in document["sessions"]})
            # The folder and its file come first: a failure leaves an unused folder, never a row without one.
            folder = self._work_path(row)
            for part in (self.root, self.root / WORK_DIRECTORY, folder.parent, folder):
                private_files.make_private_directory(part)
            _write_session_file(folder / SESSION_FILE, _session_text(row["name"], row["summary"]))
            row["created_at"] = row["updated_at"] = utc_now()
            document["sessions"].append(row)
            self._write(document)
            return dict(row)

    def rename(self, session_id, name) -> dict:
        """The owner's name, which always wins: the row keeps it and the session file's name line follows it."""
        owner = _name(name) or ""
        with self._locked():
            document = self._read()
            row = _find(document["sessions"], session_id)
            self._name_session_file(row, owner)
            name_by = "owner" if owner else None
            if row["name"] == owner and row["name_by"] == name_by:
                return dict(row)
            row["name"], row["name_by"] = owner, name_by
            self._write_row(document, row)
            return dict(row)

    def set_state(self, session_id, state) -> dict:
        """The state ball's value; the model is never told it."""
        if not isinstance(state, str) or state not in STATES:
            raise DomainError("validation_error", "A state must be one of " + ", ".join(STATES))
        with self._locked():
            document = self._read()
            row = _find(document["sessions"], session_id)
            if row["state"] == state:
                return dict(row)
            row["state"] = state
            self._write_row(document, row)
            return dict(row)

    def set_options(self, session_id, changes) -> dict:
        """The model and/or effort the session's next start uses (``None`` clears one, an absent field stays as it is).
        Only ``model`` and ``effort`` change here: the session's client is fixed at creation."""
        unknown = sorted(set(changes) - set(OPTION_FIELDS))
        if unknown:
            raise DomainError("validation_error", "Request fields are invalid",
                              field_errors={name: "unknown field" for name in unknown})
        values = {field: _text(changes[field], "A model" if field == "model" else "An effort") for field in changes}
        with self._locked():
            document = self._read()
            row = _find(document["sessions"], session_id)
            if all(row[field] == values[field] for field in values):
                return dict(row)
            row.update(values)
            self._write_row(document, row)
            return dict(row)

    def archive(self, session_id) -> dict:
        """Mark the session archived; its work folder is untouched and stays readable."""
        with self._locked():
            document = self._read()
            row = _find(document["sessions"], session_id)
            if row["archived"]:
                return dict(row)
            row["archived"] = True
            self._write_row(document, row)
            return dict(row)

    def mark_reply(self, session_id, at) -> dict:
        """Record when the session's last turn finished, as the caller observed it."""
        return self._mark(session_id, "last_reply_at", at)

    def mark_seen(self, session_id, at) -> dict:
        """Record when the owner last had the session's chat in front of him."""
        return self._mark(session_id, "seen_at", at)

    def set_conversation(self, session_id, provider, conversation_id) -> dict:
        """The client conversation a later open resumes, under the session's fixed client."""
        chosen = _provider(provider)
        identity = _text(conversation_id, "A conversation id")
        with self._locked():
            document = self._read()
            row = _find(document["sessions"], session_id)
            if row["provider"] != chosen:
                raise DomainError("validation_error", "The client is fixed for the session")
            if row["conversation_id"] == identity:
                return dict(row)
            row["conversation_id"] = identity
            self._write_row(document, row)
            return dict(row)

    def sync_session_file(self, session_id) -> dict:
        """Take the session file's summary, and its name while the owner has not named the session, into the row."""
        with self._locked():
            document = self._read()
            row = _find(document["sessions"], session_id)
            path = self._work_path(row) / SESSION_FILE
            fields = _session_fields(path)
            if fields is None:
                return dict(row)
            text, given, summary = fields
            changed = False
            if row["name_by"] == "owner":
                if given != row["name"]:
                    rewritten = _named_text(text, row["name"])
                    if rewritten is not None:
                        _write_session_file(path, rewritten)
            elif given and given != row["name"]:
                row["name"], row["name_by"] = given, "self"
                changed = True
            if row["summary"] != summary:
                row["summary"] = summary
                changed = True
            if not changed:
                return dict(row)
            self._write_row(document, row)
            return dict(row)

    def work_folder(self, session_id) -> Path:
        """The session's work folder, the client's working directory; resolving it creates nothing."""
        return self._work_path(_find(self._read()["sessions"], session_id))

    def _work_path(self, row) -> Path:
        return self.root / WORK_DIRECTORY / row["class"] / row["id"]

    def _name_session_file(self, row, name) -> None:
        """Rewrite the session file's name line, if it has a usable one, keeping everything else in it."""
        path = self._work_path(row) / SESSION_FILE
        fields = _session_fields(path)
        if fields is None or fields[1] == name:
            return
        rewritten = _named_text(fields[0], name)
        if rewritten is not None:
            _write_session_file(path, rewritten)

    def _mark(self, session_id, field, at) -> dict:
        """One of the two timestamps the unread rule compares, set to the caller's own."""
        stamp = _stamp(at)
        with self._locked():
            document = self._read()
            row = _find(document["sessions"], session_id)
            if row[field] == stamp:
                return dict(row)
            row[field] = stamp
            self._write_row(document, row)
            return dict(row)

    def _write_row(self, document, row) -> None:
        """The index with one changed row, stamped as changed."""
        row["updated_at"] = utc_now()
        self._write(document)

    @contextmanager
    def _locked(self):
        """The store's own folder, then the cross-process lock every writer of the index holds."""
        private_files.make_private_directory(self.root, parents=True)
        with locks.lock(self.root, LOCK_FILE):
            yield

    def _read(self) -> dict:
        """The stored index; one that was never written is the empty one, one that is unreadable is an error."""
        try:
            data = (self.root / INDEX_FILE).read_bytes()
        except FileNotFoundError:
            return {"schema_version": SCHEMA_VERSION, "sessions": []}
        except OSError:
            raise DomainError("operation_failed", "The expert agent session index could not be read") from None
        try:
            document = json.loads(data)
        except (ValueError, RecursionError):
            raise DomainError("operation_failed", "The expert agent session index is not valid") from None
        if (not isinstance(document, dict) or set(document) != {"schema_version", "sessions"}
                or type(document["schema_version"]) is not int or document["schema_version"] != SCHEMA_VERSION
                or not isinstance(document["sessions"], list)
                or not all(_valid_row(row) for row in document["sessions"])):
            raise DomainError("operation_failed", "The expert agent session index has an unrecognized shape")
        return document

    def _write(self, document) -> None:
        payload = json.dumps(document, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode("utf-8")
        try:
            atomic_write(self.root / INDEX_FILE, payload + b"\n", mode=0o600)
        except OSError:
            raise DomainError("operation_failed", "The expert agent session index could not be saved") from None
