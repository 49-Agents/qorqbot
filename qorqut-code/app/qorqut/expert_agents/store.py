"""Expert agent sessions: the installation's session index, the conversations found on disk, and each work folder.

An expert session is a standalone client session beside Qorqbot's own agents. It is not registered: it has no profile,
task, credential or context of its own, and nothing here is written to the operational database. The store keeps two
private files and one folder per session, all under ``<operations>/expert-agents``:

* ``index.json`` -- one row per session Qorqbot created, written by this store only, under a cross-process lock, at mode
  0600;
* ``found.json`` -- one row per conversation that a client started in the folder or below it and Qorqbot adopted
  (``found.py`` finds them), in the same words and under the same lock;
* ``work/<class id>/<session id>/`` -- the session's work folder, which is the client's working directory.

An own row holds ``id``, ``uuid`` (the runtime's internal identity), ``class``, ``name``, ``name_by`` (``owner``, ``self``
or null), ``summary``, ``state``, ``archived``, ``provider``, ``model``, ``effort``, ``conversation_id``, ``created_at``,
``updated_at``, ``last_reply_at`` and ``seen_at``. Every change to a row sets its ``updated_at``; a call that changes
nothing writes nothing.

A found row holds ``id``, ``uuid``, ``client``, ``conversation_id``, ``home``, ``default_home``, ``path``, ``cwd``,
``class``, ``group``, ``name``, ``title``, ``first_message``, ``state``, ``archived``, ``model``, ``effort``,
``created_at``, ``updated_at``, ``last_active_at``, ``last_reply_at`` and ``seen_at``. Its folder is the conversation's own
``cwd``; ``class`` is the class whose work folder holds it (null for the main folder) and ``group`` the class the owner
moved it to. ``name`` is only ever the owner's. A found row whose conversation file is gone leaves the list and stays in
the file, and one of them is never a work folder this store prepares.

An id is six characters from the alphabet Qorqbot's short record ids use, drawn with ``secrets`` and unique against every
row in both files, archived rows included. The alphabet leaves out the lookalikes ``0``, ``o``, ``1``, ``l`` and ``i``;
nothing of Qorqbot's own id pool is read or extended.

``SESSION.md`` at the top of an own session's work folder is the model's: it holds ``name`` and ``summary`` in front matter,
and ``sync_session_file`` takes its summary always and its name only while the owner has not named the session and the file
gives one. Once he has named it, his name wins and the file's line is rewritten from it, so a name the model gives
afterwards is kept nowhere. A session file that is missing or unreadable changes nothing and is not an error. A shared
folder's file is not a found conversation's, so ``sync_session_file`` does nothing for one.

``archive`` only sets the row's flag; the folder and everything in it is left as it is. A session is unread while
``last_reply_at`` is set and later than ``seen_at``. A ``found.json`` that cannot be read is written off in the log and
the own rows are still listed: one damaged file never hides them. No change to a found row is written while the file is in
that state: it is left exactly as it is, because it holds the owner's names, states and archived marks.
"""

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

LOG = logging.getLogger(__name__)

# The alphabet and length of Qorqbot's short record ids, copied; the store keeps its own pool.
ALPHABET = "23456789abcdefghjkmnpqrstuvwxyz"
ID_LENGTH = 6
ID_ATTEMPTS = 20
SCHEMA_VERSION = 1
FOUND_SCHEMA_VERSION = 1
INDEX_FILE = "index.json"
FOUND_FILE = "found.json"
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
# What a conversation found on disk holds; ``client`` is its own client and ``cwd`` its folder.
FOUND_FIELDS = ("id", "uuid", "client", "conversation_id", "home", "default_home", "path", "cwd", "class", "group",
                "name", "title", "first_message", "state", "archived", "model", "effort", "created_at", "updated_at",
                "last_active_at", "last_reply_at", "seen_at")
# What the owner may change of a session's launch without changing its client: the model and the effort.
OPTION_FIELDS = ("model", "effort")
# Where the runtime keeps each open session's host: ``<operations>/.runtime/expert-agents/<uuid>``.
RUNTIME_DIRECTORY = ".runtime"
RUNTIME_ROOT = "expert-agents"
HOST_FILE = "host.json"


def is_found(row) -> bool:
    """Whether a row is a conversation Qorqbot found on disk (``found.json``) rather than one it created (``index.json``)."""
    return isinstance(row, dict) and set(row) == set(FOUND_FIELDS)


def _lookup(rows, session_id):
    """One stored row of the given list, or None: the same id is in exactly one of the two files."""
    return next((row for row in rows if row["id"] == session_id), None)


def _find(rows, session_id) -> dict:
    """The stored row of one session; an unknown id is ``not_found``."""
    found = _lookup(rows, session_id)
    if found is None:
        raise DomainError("not_found", "Session is unavailable")
    return found


def _valid_row(row) -> bool:
    """The stored row's shape, including the two values a work-folder path is built from."""
    return (isinstance(row, dict) and set(row) == set(ROW_FIELDS)
            and isinstance(row["class"], str) and CLASS_ID.fullmatch(row["class"]) is not None
            and isinstance(row["id"], str) and len(row["id"]) == ID_LENGTH and set(row["id"]) <= set(ALPHABET))


def _valid_found_row(row) -> bool:
    """The stored found row's shape: the fields of a conversation, and the path a later open resumes from."""
    return (isinstance(row, dict) and set(row) == set(FOUND_FIELDS)
            and isinstance(row["id"], str) and len(row["id"]) == ID_LENGTH and set(row["id"]) <= set(ALPHABET)
            and row["client"] in PROVIDERS
            and all(isinstance(row[name], str) and row[name] for name in ("conversation_id", "path", "cwd", "home",
                                                                          "uuid"))
            and isinstance(row["default_home"], bool)
            and (row["class"] is None or (isinstance(row["class"], str) and CLASS_ID.fullmatch(row["class"]) is not None))
            and (row["group"] is None or (isinstance(row["group"], str) and CLASS_ID.fullmatch(row["group"]) is not None))
            and all(isinstance(row[name], str) for name in ("name", "title", "first_message"))
            and row["state"] in STATES
            and isinstance(row["archived"], bool)
            and all(row[name] is None or isinstance(row[name], str) for name in ("model", "effort", "last_active_at",
                                                                                 "last_reply_at", "seen_at"))
            and isinstance(row["created_at"], str) and isinstance(row["updated_at"], str))


def _new_id(taken) -> str:
    """A free session id, drawn at most ``ID_ATTEMPTS`` times against every row in both files."""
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


def named_text(text, name):
    """A Markdown file's text with only its front matter ``name`` line set; None when it has no front matter block."""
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
        self._warned = False        # a damaged ``found.json`` is written off in the log once, not on every poll

    # -- reading ------------------------------------------------------------------------------------------------------

    def list(self, include_archived=False) -> list[dict]:
        """Every session's row, found conversations included, archived ones left out unless asked for, the most recently
        changed first. A found conversation whose file is gone leaves the list."""
        return self._sorted(self._read()["sessions"] + self._listed_found(), include_archived)

    def own_rows(self, include_archived=False) -> list[dict]:
        """The rows Qorqbot created, without the conversations it found: what a session's own work folder is built for."""
        return self._sorted(self._read()["sessions"], include_archived)

    def get(self, session_id) -> dict:
        """One session's row, of either kind; an unknown id is ``not_found``."""
        return dict(_find(self._read()["sessions"] + self._found_rows(), session_id))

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
            row["id"] = _new_id({stored["id"] for stored in document["sessions"]}
                                | {stored["id"] for stored in self._found_rows()})
            # The folder and its file come first: a failure leaves an unused folder, never a row without one.
            folder = self._work_path(row)
            for part in (self.root, self.root / WORK_DIRECTORY, folder.parent, folder):
                private_files.make_private_directory(part)
            _write_session_file(folder / SESSION_FILE, _session_text(row["name"], row["summary"]))
            row["created_at"] = row["updated_at"] = utc_now()
            document["sessions"].append(row)
            self._write(document)
            return dict(row)

    # -- what the owner changes, of either kind --------------------------------------------------------------

    def rename(self, session_id, name) -> dict:
        """The owner's name, which always wins: the row keeps it and an own session's file name line follows it."""
        owner = _name(name) or ""

        def change(row):
            if is_found(row):
                if row["name"] == owner:
                    return False
                row["name"] = owner
                return True
            self._name_session_file(row, owner)
            name_by = "owner" if owner else None
            if row["name"] == owner and row["name_by"] == name_by:
                return False
            row["name"], row["name_by"] = owner, name_by
            return True
        return self._change(session_id, change)

    def set_state(self, session_id, state) -> dict:
        """The state ball's value; the model is never told it."""
        if not isinstance(state, str) or state not in STATES:
            raise DomainError("validation_error", "A state must be one of " + ", ".join(STATES))

        def change(row):
            if row["state"] == state:
                return False
            row["state"] = state
            return True
        return self._change(session_id, change)

    def set_options(self, session_id, changes) -> dict:
        """The model and/or effort the session's next start uses (``None`` clears one, an absent field stays as it is).
        Only ``model`` and ``effort`` change here: the session's client is fixed at creation."""
        unknown = sorted(set(changes) - set(OPTION_FIELDS))
        if unknown:
            raise DomainError("validation_error", "Request fields are invalid",
                              field_errors={name: "unknown field" for name in unknown})
        values = {field: _text(changes[field], "A model" if field == "model" else "An effort") for field in changes}

        def change(row):
            if all(row[field] == values[field] for field in values):
                return False
            row.update(values)
            return True
        return self._change(session_id, change)

    def archive(self, session_id) -> dict:
        """Mark the session archived; its work folder is untouched and stays readable."""

        def change(row):
            if row["archived"]:
                return False
            row["archived"] = True
            return True
        return self._change(session_id, change)

    def mark_reply(self, session_id, at) -> dict:
        """Record when the session's last turn finished, as the caller observed it."""
        return self._mark(session_id, "last_reply_at", at)

    def mark_seen(self, session_id, at) -> dict:
        """Record when the owner last had the session's chat in front of him."""
        return self._mark(session_id, "seen_at", at)

    def set_group(self, session_id, class_id) -> dict:
        """Move a found conversation to a class of the owner's choosing: only one that sits in no class folder, and only
        to a class this installation has loaded. ``None`` puts it back among the ungrouped ones."""
        target = None if class_id is None else _class_id(class_id)
        with self._locked():
            if _lookup(self._read()["sessions"], session_id) is not None:
                raise DomainError("validation_error", "Only a conversation found on disk can be moved to a class")
            document = self._read_found()
            row = _lookup(document["conversations"], session_id)
            if row is None:
                raise DomainError("not_found", "Session is unavailable")
            if row["class"] is not None:
                raise DomainError("validation_error", "This session is in its class's folder already")
            if target is not None and not self._class_loaded(target):
                raise DomainError("validation_error", "The class " + target + " is not loaded")
            if row["group"] == target:
                return dict(row)
            row["group"] = target
            self._write_found_row(document, row)
            return dict(row)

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
        """Take the session file's summary, and its name while the owner has not named the session, into the row. A found
        conversation's row is left as it is: a shared folder's file is not that conversation's."""
        with self._locked():
            document = self._read()
            row = _lookup(document["sessions"], session_id)
            if row is None:
                return dict(_find(self._found_rows(), session_id))
            path = self._work_path(row) / SESSION_FILE
            fields = _session_fields(path)
            if fields is None:
                return dict(row)
            text, given, summary = fields
            changed = False
            if row["name_by"] == "owner":
                if given != row["name"]:
                    rewritten = named_text(text, row["name"])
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
        """The session's work folder, the client's working directory; resolving it creates nothing. A found conversation's
        folder is the one the client ran in."""
        row = _find(self._read()["sessions"] + self._found_rows(), session_id)
        return Path(row["cwd"]) if is_found(row) else self._work_path(row)

    # -- the conversations found on disk ---------------------------------------------------------------

    def adopt(self, conversations) -> int:
        """A row for each conversation found on disk that has none and is not an own session's, and the fields the files
        say refreshed. Archived rows count, so nothing archived comes back, and nothing is written unless something
        changed. Answers how many rows were added."""
        from . import found as found_module
        scanned = [item for item in conversations or () if _conversation_fields(item)]
        added = 0
        with self._locked():
            document = self._read()
            found = self._read_found()
            owned = self._owned_conversations(document["sessions"])
            taken = {row["id"] for row in document["sessions"]} | {row["id"] for row in found["conversations"]}
            known = {}                           # a conversation keeps its own client and id, so that pair names its row
            for row in found["conversations"]:
                known.setdefault((row["client"], row["conversation_id"]), row)
            # The class of each folder, looked for once in this call: many conversations share one.
            class_of = functools.cache(lambda cwd: found_module.work_class(cwd, self.root))
            changed, now = False, utc_now()
            for item in scanned:
                if item.conversation_id in owned:
                    continue
                row = known.get((item.client, item.conversation_id))
                if row is None:
                    row = self._new_found_row(item, _new_id(taken), now, class_of(item.cwd))
                    taken.add(row["id"])
                    found["conversations"].append(row)
                    known[item.client, item.conversation_id] = row
                    added += 1
                    changed = True
                elif self._refreshed_found_row(row, item, now, class_of(item.cwd)):
                    changed = True
            if changed:
                self._write_found(found)
        return added

    def _owned_conversations(self, rows) -> set:
        """The conversations Qorqbot's own sessions hold.

        An own row's ``conversation_id`` is written on the first tick, and until then the very host that opened it already
        carries the id in its ``host.json``: without that second reading every new chat would appear twice for a moment."""
        owned = set()
        for row in rows:
            if isinstance(row.get("conversation_id"), str) and row["conversation_id"]:
                owned.add(row["conversation_id"])
        from qorqut.managed_runtime import state as layout
        for row in rows:
            record = layout.read_json(self._host_folder(row.get("uuid")) / HOST_FILE)
            if isinstance(record, dict) and isinstance(record.get("session_id"), str) and record["session_id"]:
                owned.add(record["session_id"])
        return owned

    def _host_folder(self, identity) -> Path:
        """Where the runtime keeps one open session's host, named by its own internal identity."""
        return self.root.parent / RUNTIME_DIRECTORY / RUNTIME_ROOT / str(identity or "")

    def _new_found_row(self, conversation, session_id, now, class_id) -> dict:
        return {
            "id": session_id,
            "uuid": str(uuid4()),
            "client": conversation.client,
            "conversation_id": conversation.conversation_id,
            "home": conversation.home,
            "default_home": bool(conversation.default_home),
            "path": conversation.path,
            "cwd": conversation.cwd,
            "class": class_id,
            "group": None,
            "name": "",
            "title": conversation.title or "",
            "first_message": conversation.first_message,
            "state": "open",
            "archived": False,
            "model": None,
            "effort": None,
            "created_at": now,
            "updated_at": now,
            "last_active_at": conversation.last_active_at,
            "last_reply_at": None,
            "seen_at": None,
        }

    def _refreshed_found_row(self, row, conversation, now, class_id) -> bool:
        """What the files say about a stored conversation, into its row; True when anything changed."""
        values = {
            "home": conversation.home,
            "default_home": bool(conversation.default_home),
            "path": conversation.path,
            "cwd": conversation.cwd,
            "class": class_id,
            "title": conversation.title or "",
            "first_message": conversation.first_message,
            "last_active_at": conversation.last_active_at,
        }
        changed = any(row[field] != value for field, value in values.items())
        if changed:
            row.update(values)
            row["updated_at"] = now
        return changed

    def _read_found(self) -> dict:
        """The found conversations' file; one that was never written is the empty one, one that cannot be read is an error,
        so nothing is ever written over rows that were not read."""
        try:
            data = (self.root / FOUND_FILE).read_bytes()
        except FileNotFoundError:
            return {"schema_version": FOUND_SCHEMA_VERSION, "conversations": []}
        except OSError:
            raise DomainError("operation_failed", "The file of the conversations found on disk could not be read") from None
        try:
            document = json.loads(data)
        except (ValueError, RecursionError):
            raise DomainError("operation_failed", "The file of the conversations found on disk is not valid") from None
        if (not isinstance(document, dict) or set(document) != {"schema_version", "conversations"}
                or type(document["schema_version"]) is not int
                or document["schema_version"] != FOUND_SCHEMA_VERSION
                or not isinstance(document["conversations"], list)
                or not all(_valid_found_row(row) for row in document["conversations"])):
            raise DomainError("operation_failed", "The file of the conversations found on disk has an unrecognized shape")
        return document

    def _found_rows(self) -> list:
        """The found rows for a caller that only reads them: a file that cannot be read is logged once and gives none, so
        the own rows are still listed."""
        try:
            rows = self._read_found()["conversations"]
        except DomainError as error:
            if not self._warned:
                self._warned = True
                LOG.warning("%s; the sessions Qorqbot created are listed without it, and it is left as it is", error.message)
            return []
        self._warned = False
        return rows

    def _write_found(self, document) -> None:
        payload = json.dumps(document, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode("utf-8")
        try:
            atomic_write(self.root / FOUND_FILE, payload + b"\n", mode=0o600)
        except OSError:
            raise DomainError("operation_failed", "The conversations found on disk could not be saved") from None

    def _write_found_row(self, document, row) -> None:
        row["updated_at"] = utc_now()
        self._write_found(document)

    def _listed_found(self) -> list:
        """The found rows whose conversation file is still there: one whose file is gone leaves the list."""
        return [row for row in self._found_rows() if _file_there(row["path"])]

    def _class_loaded(self, class_id) -> bool:
        from . import classes
        return (self.root / classes.LOADED_CLASSES / class_id / classes.CLASS_FILE).is_file()

    # -- the two files together ------------------------------------------------------------------------

    def _change(self, session_id, change) -> dict:
        """Apply ``change(row)`` to the one stored row with this id, in whichever file holds it; write only if it says so."""
        with self._locked():
            document = self._read()
            row = _lookup(document["sessions"], session_id)
            if row is not None:
                if change(row):
                    self._write_row(document, row)
                return dict(row)
            found = self._read_found()
            row = _lookup(found["conversations"], session_id)
            if row is None:
                raise DomainError("not_found", "Session is unavailable")
            if change(row):
                self._write_found_row(found, row)
            return dict(row)

    def _mark(self, session_id, field, at) -> dict:
        """One of the two timestamps the unread rule compares, set to the caller's own."""
        stamp = _stamp(at)

        def change(row):
            if row[field] == stamp:
                return False
            row[field] = stamp
            return True
        return self._change(session_id, change)

    @staticmethod
    def _sorted(rows, include_archived) -> list:
        if not include_archived:
            rows = [row for row in rows if not row["archived"]]
        return [dict(row) for row in sorted(rows, key=lambda row: (row["updated_at"], row["created_at"], row["id"]),
                                            reverse=True)]

    # -- an own session's folder and file ---------------------------------------------------------------

    def _work_path(self, row) -> Path:
        return self.root / WORK_DIRECTORY / row["class"] / row["id"]

    def _name_session_file(self, row, name) -> None:
        """Rewrite the session file's name line, if it has a usable one, keeping everything else in it."""
        path = self._work_path(row) / SESSION_FILE
        fields = _session_fields(path)
        if fields is None or fields[1] == name:
            return
        rewritten = named_text(fields[0], name)
        if rewritten is not None:
            _write_session_file(path, rewritten)

    def _write_row(self, document, row) -> None:
        """The index with one changed row, stamped as changed."""
        row["updated_at"] = utc_now()
        self._write(document)

    @contextmanager
    def _locked(self):
        """The store's own folder, then the cross-process lock every writer of the two files holds."""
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


def _conversation_fields(item) -> bool:
    """What a scanned conversation must carry for a row to be built from it."""
    return all(isinstance(getattr(item, name, None), str) and getattr(item, name)
               for name in ("conversation_id", "path", "cwd")) and getattr(item, "client", None) in PROVIDERS


def _file_there(path) -> bool:
    """Whether a found conversation's file is still there; a path this process may not read is not that."""
    try:
        return os.path.isfile(path)
    except (TypeError, ValueError):
        return False