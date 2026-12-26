"""Places lie below the installation folder. ``*`` matches within one name, ``{project}`` is each registered project's folder."""
from collections import Counter
from contextlib import closing, contextmanager, ExitStack
import errno
from fnmatch import fnmatchcase
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import posixpath
import shutil
import sqlite3
import stat
import tarfile
import time
from typing import NamedTuple

from qorqut_agentic.store import LOCK_NAME, Store
from qorqut_operations.contracts import DomainError, canonical_bytes
from qorqut_operations.storage.safe_io import TEMPORARY_PREFIXES, atomic_write
from qorqut_system import locks, private_files
from qorqut_system.errors import PrivateFileError

from qorqut.expert_agents import prepare as session_files
from qorqut.expert_agents.store import FOUND_FILE, INDEX_FILE, LOCK_FILE, SESSION_FILE, SessionStore
from qorqut.managed_runtime.state import LOCK_FILE as HOST_LOCK_FILE, lock_held
from qorqut.migration.authority import AuthorityError
from qorqut.migration.snapshots import SourceManifest, _digest, _fsync_directory, _relative
from qorqut.operations_history.composition import history_for

FOLDER = "installation"  # a generation's folder for these parts
_MANIFEST, _ARCHIVE, _STORES = "manifest.json", "files.tar", "stores"
_BLOCK = 1024 * 1024
AGAIN_FILES, AGAIN_BYTES = 1000, 64 * 1024 * 1024  # how much of the agents' changed files is tried again


class Part(NamedTuple):
    name: str
    places: tuple
    needed: tuple = ()  # places without which a start fails
    stores: tuple = ()  # SQLite files, copied with the backup API
    skip: tuple = ()  # never copied
    git: tuple = ()  # Git folders, whose lock files are not copied
    reason: str = ""
    what_to_do: str = ""
    owner: str = ""  # the name that the owner reads


def _saved(name, owner, *places, **options):
    return Part(name, places, owner=owner, **options)


def _omitted(name, owner, reason, what_to_do, *places):
    return Part(name, places, reason=reason, what_to_do=what_to_do, owner=owner)


def _in(folder, names):
    return tuple(folder + name for name in names.split())


_RUNTIME, _EXPERTS = "operations/.runtime/", "operations/expert-agents/"
_WORK, _TRANSCRIPTS = _EXPERTS + "work/", _EXPERTS + "transcripts/"  # work/<class>/<session>/ is one session's folder
_INDEX, _FOUND = _EXPERTS + INDEX_FILE, _EXPERTS + FOUND_FILE
PRIVACY = "private/extensions/whatsapp/privacy.json"
_PRIVACY_LIMIT = 256 * 1024
_SESSION_KEYS = _in(_WORK + "*/*/", ".expert/credential .mcp.json .codex/config.toml")
_OWN_LOCKS = (_RUNTIME + "agentic/authoring.lock", _EXPERTS + "index.lock", _RUNTIME + "dashboard-preferences/*.lock")
# Left over from sharing a Windows Edge tab, which is gone. Not saved any more, but a backup made before may hold them.
_RETIRED_SETTINGS = ("config/windows-edge-browser-agent", "config/windows-edge-default-agent")
_CONNECT = "private/extensions/"

# The order is the order in the archive.
SAVED = (
    _saved("agentic", "Agents' instructions", "operations/agentic", needed=("operations/agentic",),
           git=("operations/agentic/.git",)),
    _saved("agentic_state", "Agents' instructions", _RUNTIME + "agentic", needed=(_RUNTIME + "agentic",), skip=_OWN_LOCKS,
           stores=(_RUNTIME + "agentic/state.sqlite3",)),
    _saved("settings", "Settings", *_in(
        "config/", "agentic-layer.json agentic-layer-history extensions.json initialization-receipt.json "
        "global-agent-workspaces.json operational-timezone own-client-homes installation.json backup.json"),
        needed=("config/agentic-layer.json",)),
    _saved("history", "History of changes", *_in(_RUNTIME, "history.git history-status.json"),
           needed=(_RUNTIME + "history.git",), git=(_RUNTIME + "history.git",)),
    _saved("operations_git", "History of changes", "operations/.git", git=("operations/.git",)),
    _saved("extension_folders", "Extensions", "extensions", skip=("extensions/telegram",)),
    _saved("extension_guidance", "Extensions", "operations/extensions"),
    _saved("expert_agents", "Expert agents and their work", "operations/expert-agents",
           skip=(*_SESSION_KEYS, *_OWN_LOCKS, _TRANSCRIPTS + "*/*/.lock")),
    _saved("context_questions", "Context", _RUNTIME + "context-questions.sqlite3",
           stores=(_RUNTIME + "context-questions.sqlite3",)),
    _saved("overseer_archive", "Overseer archive", _RUNTIME + "overseer/archive",
           stores=(_RUNTIME + "overseer/archive/capture-index.sqlite3",)),
    _saved("preferences", "Dashboard preferences", *_in(
        _RUNTIME, "dashboard-preferences context-filing.json connector-gate-used.json moved-files.json"), skip=_OWN_LOCKS),
    _saved("retired_archives", "Archives of older versions", "operations/.qorqut/legacy", "{project}/.qorqut/legacy"),
    _saved("whatsapp_privacy", "WhatsApp chat privacy choices", PRIVACY),  # read on its own, by ``_privacy``
)
LEFT_OUT = (
    _omitted("project_code", "Project code", "A nightly backup does not hold project code: it can be very large.",
             "Use a full backup, or keep the code in its own repository.", "{project}/code", "{project}/.git"),
    _omitted("database_copies", "Old copies of the database",
             "Old full copies of the database, made before an extension's tables were created.",
             "Nothing: the extension's tables are in the saved database.", "extension-backups"),
    _omitted("project_backups", "Backups of project databases",
             "Copies of a project's own outside database, made by their own routine.", "The routine makes new copies.",
             _RUNTIME + "project-backups"),
    _omitted("owner_token", "Owner token", "The owner token is not saved.", "The restore writes a new one.",
             "config/owner-token"),
    _omitted("connections", "Sign-ins of your connections", "The sign-ins of your connections are not saved.",
             "Connect each one again.", *_in("private/", "extensions slack whatsapp* mail-engine"),
             *_in("config/", "calendar.json treg-key openrouter-key whatsapp-personal.json telegram.json")),
    # The next three lie in places of the row above, and are told on their own.
    _omitted("whatsapp_messages", "Received WhatsApp messages",
             "The messages that Qorqbot received from WhatsApp are not saved. Most of them are normally still on your phone.",
             "Link WhatsApp again. Qorqbot may then get only a part of the older messages.",
             *_in(_CONNECT + "whatsapp/data/", "messages.sqlite3 messages.sqlite3-wal messages.sqlite3-shm")),
    _omitted("mail_and_whatsapp_records", "Records of mail and WhatsApp actions",
             "The record of mail changes made by agents, and the WhatsApp files that wait for your approval, are not saved.",
             "Sent mails and drafts are in your mailbox. If a mail change was unfinished, check it there. Propose a waiting "
             "file again.", _CONNECT + "mail", _CONNECT + "whatsapp/data/outbox", "private/mail-engine"),
    _omitted("treg_price_limit", "treg price limit",
             "If you set a lower price limit for treg lookups, it is not saved. After you connect treg again, the limit is 1.00 "
             "US dollar for one lookup until you set it.", "Set your limit again right after you connect treg.",
             _CONNECT + "treg/settings.json"),
    _omitted("sign_ins", "Your Qorqbot sign-in", "Your Qorqbot sign-in is not saved.", "Sign in again.",
             _RUNTIME + "account.json"),
    _omitted("session_keys", "Access keys of expert agents", "The access keys of expert agents are not saved.",
             "Qorqbot makes new ones when a session opens.", *_SESSION_KEYS),
    _omitted("client_homes", "Sign-ins of Claude Code and Codex",
             "The sign-in and session files of Claude Code and Codex hold sign-ins.", "Sign in again.", "home"),
    _omitted("agent_trust", "Your consent for agent programs", "A consent should be given again on a new computer.",
             "Qorqbot asks.", _RUNTIME + "agent-trust.json"),
    _omitted("message_spool", "Waiting Telegram messages", "Old messages must not be sent again.", "Nothing.",
             "extensions/telegram"),
    _omitted("earlier_backups", "Earlier backups", "Not part of the state.", "Keep them where they are.",
             _RUNTIME + "backups", "restore-replaced"),
    _omitted("logs", "Logs", "Not part of the state.", "Nothing.", "logs"),
    _omitted("programs", "Downloaded programs", "Downloaded or running programs.", "Qorqbot installs them again.",
             _RUNTIME + "chrome", "run", "runtime"),
    _omitted("browser_profiles", "Browser profiles", "Browser profiles hold web sign-ins.", "Sign in again.",
             *_in(_RUNTIME, "agent-browsers browser-turns browser-surfaces.json sign-ins.json"),
             "config/browser-desktops", "{project}/browser"),
    _omitted("caches", "Search indexes and exports", "Made again by the product.", "Nothing.",
             *_in(_RUNTIME, "agentic-verified trace.sqlite3* history-files.json context-search.sqlite3*"),
             "operations/exports", "{project}/exports"),
    _omitted("runtime_state", "Files of the running Qorqbot", "Belongs to the running process or to the old folders.",
             # ``attention-workflow-context`` is of a retired feature, in installations that had it.
             "Nothing.", *_in(_RUNTIME, "locks staging managed-agents instance-lifetime.lock history.lock "
                              "attention-workflow-context.* .history-init-* restore-incomplete.json* maintenance-gate.json "
                              "restore-placed.json"),
             *_in("config/", "agentic-copy-identity.json extension-install.json extension-change.json .agentic-layer.pending"),
             *_in(_RUNTIME, "expert-agents oncall"), *_OWN_LOCKS, *_RETIRED_SETTINGS),
    _omitted("overseer_worktrees", "Unfinished Overseer work", "Half-finished applications.", "Nothing.",
             "operations/.agentic-worktrees", _RUNTIME + "agentic-worktrees"),
)
_OWNER_NAMES = {**{part.name: part.owner for part in (*SAVED, *LEFT_OUT)},
                "database": "Database", "context": "Context", "documents": "Documents and project files"}


def owner_name(part):
    return _OWNER_NAMES[part]


# What the owner reads when the cause of a failed backup is no part.
FINISH_EXTENSION = "An extension change is unfinished. Start Qorqbot to finish it, then make the backup again."
INTERRUPTED_INSTRUCTION = ("An instruction change was interrupted. Stop Qorqbot and start it again. If the start is "
                           "refused, its message names the command that repairs it.")
SOMETHING_CHANGED = "Something changed while the backup was made. Make the backup again."
CHANGE_NOT_FINISHED = "A file change is not finished yet. Make the backup again in a few minutes."
DISK_FULL = ("There is not enough free space for the backup. Check the disk where the backups are kept and the system "
             "disk. Free some space on the full one, then make the backup again.")
RESTIC_DID_NOT_FINISH = "The program that stores the full backup did not finish. Make the backup again."

# SQLite's backup API reads these together with their store.
_SIDE_FILES = tuple(store + suffix for part in SAVED for store in part.stores for suffix in ("-wal", "-shm", "-journal"))
# Every known place, first those that the database, the authored files and the Context of a backup hold.
_PLACES = (
    *_in(_RUNTIME, "operations.sqlite3* browser-session.key* maintenance artifacts context"),
    *_in("operations/", ".env CLAUDE.md README.md .gitignore .gitattributes context context-graph files agents learnings routines "
         "projects notes"),
    *_SIDE_FILES, *(place for part in (*SAVED, *LEFT_OUT) for place in part.places))


def _match(names, pattern):
    return len(names) == len(pattern) and all(map(fnmatchcase, names, pattern))


def matches(relative, patterns):
    names = relative.split("/")
    return any(_match(names, pattern.split("/")) for pattern in patterns)


def _leads_to_a_place(relative):
    """Whether ``relative`` is a folder above a known place."""
    names = relative.split("/")
    return any(len(place) > len(names) and _match(names, place[:len(names)]) for place in (place.split("/") for place in _PLACES))


def survey(paths):
    unknown, pending = [], [""]
    while pending:
        folder = pending.pop()
        for name in os.listdir(paths.instance_root / folder):
            relative, path = folder + name, paths.instance_root / folder / name
            if name.startswith(TEMPORARY_PREFIXES) or matches(relative, _PLACES):
                continue
            if _leads_to_a_place(relative) and path.is_dir() and not path.is_symlink():
                pending.append(relative + "/")
            else:
                unknown.append(shown(relative))
    return sorted(unknown)


def left_out(*, full=False, privacy=False):
    privacy = " Your WhatsApp chat privacy choices are saved." if privacy else ""
    return [{"part": part.name, "name": part.owner, "reason": part.reason + (privacy if part.name == "connections" else ""),
             "what_to_do": part.what_to_do}
            for part in LEFT_OUT if not (full and part.name == "project_code")]


def for_the_owner(left_out):
    return [row for row in left_out if not row["what_to_do"].startswith(("Nothing", "Qorqbot ", "The "))]


_CHANGED = "It changed while the backup was made."
_TOO_LONG = "a path that is too long"
_SPECIAL = ("a socket", "a pipe", "a device")


def omissions_message(unknown, not_saved, listed_by, working=()):
    """``listed_by`` says where the lists are, as in "The job's result"."""
    lacks = []
    if unknown:
        more = f" and {len(unknown) - 5} more" if len(unknown) > 5 else ""
        lacks.append("these entries are not in it, because Qorqbot does not know them: "
                     f"{', '.join(unknown[:5])}{more}. Keep your own copy of them.")
    causes, special, private = Counter(), 0, []
    for entry in not_saved:
        reason = entry["reason"]
        if entry["path"] == PRIVACY:
            private.append("your WhatsApp chat privacy choices are not in it. Their file " + reason.removeprefix("It "))
        elif entry["kind"] != "file":
            special += 1
        else:
            causes["no permission" if reason.startswith("no permission") else
                   "changed while the backup was made" if reason == _CHANGED else reason] += 1
    if count := causes.total():
        lacks.append(("1 file or folder in the work of expert sessions is" if count == 1 else
                      f"{count} files or folders in the work of expert sessions are") + " not in it: "
                     + ", ".join(f"{cause} ({number})" for cause, number in causes.most_common()) + ".")
    if special:
        lacks.append("1 special file, such as a socket, is not in it; no backup can hold it." if special == 1 else
                     f"{special} special files, such as sockets, are not in it; no backup can hold them.")
    lacks += private
    said = ["The backup is saved, but " + " Also, ".join(lacks)] if lacks else []
    if lacks and not_saved:
        said.append(f"{listed_by} lists {'it' if len(not_saved) == 1 else 'them all'}.")
    for session in working:
        said.append(f'The expert session "{shown(session["name"])}" was working while this backup was made. '
                    "Files in its folder may not fit together.")
        if count := session["not_saved"]:
            said.append("1 of its files was not saved." if count == 1 else f"{count} of its files were not saved.")
    return " ".join(said) or None


def shown(name):
    text = name.encode("utf-8", "surrogateescape").decode("utf-8", "backslashreplace")
    return "".join(c if c.isprintable() else c.encode("unicode_escape").decode("ascii") for c in text)


def _fault(code, part, message, path=None, *, retryable=False, **details):
    details = {"part": part, **details}
    if path is not None:
        details["path"] = shown(str(path))
        message += ": " + details["path"]
    return DomainError(code, message, retryable=retryable, details=details)


def _incomplete(part, problem, path=None, **options):
    return _fault("backup_incomplete", part, f"The part {part} {problem}", path, parts=[owner_name(part)], **options)


def _changed(part, path=None):
    return _fault("backup_incomplete", part, f"The part {part} changed while it was captured", path, retryable=True,
                  owner_message=SOMETHING_CHANGED)


def _damaged(part, path=None):
    return _fault("invalid_backup", part, f"The backup's part {part} is missing, cut off or changed", path)


def _unrestorable(path, reason):
    return _fault("invalid_backup", FOLDER, "The backup holds what cannot be restored, " + reason, path)


def _in_work(relative):
    """Agents write there as they like: what cannot be saved is named and stops no backup."""
    return relative.startswith(_WORK)


def _grows(relative):
    """Whether changes are normal during a backup."""
    return relative.startswith((_WORK, _TRANSCRIPTS))


def _below_one(path, folders):
    return any(path == folder or path.startswith(folder + "/") for folder in folders)


def _unnameable(name):
    try:
        name.encode()
    except UnicodeEncodeError:
        return "a name that is not valid UTF-8"
    return "a name with a backslash" if "\\" in name else None


INDEX_WAIT = 10.0  # seconds; writes are closed meanwhile


@contextmanager
def _list_locked(root):
    """``SessionStore`` itself waits without end, but writes are closed meanwhile."""
    until = time.monotonic() + INDEX_WAIT
    with closing(locks.open_lock(root, LOCK_FILE)) as handle:
        while True:
            try:
                handle.acquire(wait=False)
                break
            except BlockingIOError:
                if time.monotonic() >= until:
                    raise
                time.sleep(0.05)
        yield


def _index(paths):
    """``(bytes of the list or None, rows of Qorqbot's own sessions, bytes of the found conversations or None)``."""
    store = SessionStore(paths.expert_agents)
    if store.root.is_symlink() or not store.root.is_dir():
        return None, [], None

    def held(name):
        try:
            return (store.root / name).read_bytes()
        except FileNotFoundError:
            return None

    try:
        with _list_locked(store.root):
            return held(INDEX_FILE), store.own_rows(include_archived=True), held(FOUND_FILE)
    except (DomainError, OSError) as error:
        busy = isinstance(error, BlockingIOError)
        raise _incomplete("expert_agents", "holds a session index that " + ("is in use" if busy else "cannot be read"), _INDEX,
                          retryable=busy) from error


def _session_folder(row):
    return f"{_WORK}{row['class']}/{row['id']}"


class _Sessions(NamedTuple):
    """What a complete backup must not lack below ``work``."""
    folders: set  # ``work``, and each session's class folder and work folder
    files: set  # Qorqbot's own files in those
    above: set  # the folders on the way to them


def _sessions(rows):
    known = _Sessions({_WORK[:-1]}, set(), set())
    for row in rows:
        session = _session_folder(row)
        known.folders.update((session, posixpath.dirname(session)))
        for name in (session_files.AGENTS_FILE, session_files.CLAUDE_FILE, session_files.CLAUDE_SETTINGS,
                     session_files.CODEX_HOOKS, session_files.LAUNCH_SETTINGS, SESSION_FILE):
            known.files.add(f"{session}/{name}")
            known.above.update(f"{session}/{parent}" for parent in PurePosixPath(name).parents if parent.name)
    return known


def _open_sessions(paths):
    """The ``uuid`` of each session whose host runs."""
    hosts = _RUNTIME + "expert-agents"
    try:
        root = paths.instance_root / hosts
        return {folder.name for folder in (root.iterdir() if root.is_dir() else ())
                if folder.is_dir() and not folder.is_symlink() and lock_held(folder / HOST_LOCK_FILE)}
    except OSError as error:
        raise _fault("backup_incomplete", "expert_agents", "Which expert sessions are open cannot be read", hosts,
                     parts=[owner_name("expert_agents")]) from error


def _open_unchanged(path, number):
    """``None`` when ``path`` is no longer the file with this inode number."""
    try:
        descriptor = private_files.open_read(path.parent, path.name, nonblock=True)
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError as error:
        if error.errno in (errno.ELOOP, errno.ENXIO):  # a link or a socket has taken its place
            return None
        raise
    info = os.fstat(descriptor)
    if stat.S_ISREG(info.st_mode) and info.st_ino == number:
        return os.fdopen(descriptor, "rb")
    os.close(descriptor)


class _Source:
    """Fills what a file lacks or refuses with zeros: ``addfile`` then fails only for the backup's own disk."""

    def __init__(self, content):
        self.content, self.sha256, self.held, self.error = content, hashlib.sha256(), 0, None

    def read(self, size):
        data = b""
        if self.error is None:
            try:
                data = self.content.read(size)
            except OSError as error:
                self.error = error
        self.sha256.update(data)
        self.held += len(data)
        return data.ljust(size, b"\0")


def _work_digest(path, number, size):
    """Of the first ``size`` bytes: the file can grow without end."""
    content = _open_unchanged(path, number)
    if content is None:
        return None
    digest = hashlib.sha256()
    with content:
        while size and (block := content.read(min(size, _BLOCK))):
            digest.update(block)
            size -= len(block)
    return digest.hexdigest()


class _NotWritten(Exception):
    """Its cause is a fault of the backup's own disk."""


def _second_try(source, copy, room):
    """``(size, mode, sha256)``, or ``None`` when it changed again. An ``OSError`` is one of reading ``source``."""
    def look():
        try:
            return source.lstat()
        except (FileNotFoundError, NotADirectoryError):
            return None

    before = look()
    if before is None or not stat.S_ISREG(before.st_mode) or before.st_size > room:
        return None
    content = _open_unchanged(source, before.st_ino)
    if content is None:
        return None
    with content:
        reader, left = _Source(content), before.st_size
        try:
            with copy.open("wb") as output:
                private_files.set_private(copy)
                while left and not reader.error:
                    left -= output.write(reader.read(min(left, _BLOCK)))
        except OSError as error:
            raise _NotWritten from error
        if reader.error:
            raise reader.error
    after = look()
    if (after is None or reader.held != before.st_size or
            any(getattr(before, name) != getattr(after, name) for name in ("st_size", "st_mtime_ns", "st_ino"))):
        return None
    return before.st_size, stat.S_IMODE(before.st_mode) & 0o777, reader.sha256.hexdigest()


def _leaves_its_session(path, target):
    """By the text of ``target`` alone."""
    names = path.split("/")
    return (len(names) <= 5 or posixpath.isabs(target)
            or not _below_one(posixpath.normpath(posixpath.join(*names[:-1], target)), ["/".join(names[:5])]))


def _look(paths, part, projects, sessions, *, hashes=True):
    """By path: ``None`` for a folder, ``(size, mtime_ns, inode, mode, sha256)``, ``("link", target)`` or ``("not_saved",
    reason)``. Without ``hashes``, files that may grow are not read."""
    if part.name == "whatsapp_privacy":
        return {}
    found, root = {}, paths.instance_root
    # A restore first builds in a folder with a longer name: 512 bytes are kept free. Windows has no ``pathconf``.
    longest = (os.pathconf(root, "PC_PATH_MAX") if hasattr(os, "pathconf") else 32767) - 512

    def refuse(problem, relative):
        raise _incomplete(part.name, "holds " + problem, relative)

    def held(relative, path, info, loose):
        if stat.S_ISREG(info.st_mode):
            digest = (_digest(path) if not _grows(relative) else
                      _work_digest(path, info.st_ino, info.st_size) if hashes else None)
            return info.st_size, info.st_mtime_ns, info.st_ino, stat.S_IMODE(info.st_mode) & 0o777, digest
        own = relative in sessions.files
        if loose and stat.S_ISLNK(info.st_mode):
            target = private_files.read_link(path)
            reason = _unnameable(target.replace("\\", "/"))
            if not (own or relative in sessions.above) or not (reason or _leaves_its_session(relative, target)):
                return ("not_saved", "a link to " + reason) if reason else ("link", target)
        elif loose and not own:
            return "not_saved", _SPECIAL[0 if stat.S_ISSOCK(info.st_mode) else 1 if stat.S_ISFIFO(info.st_mode) else 2]
        refuse("a link or special file", relative)

    def enter(relative):
        """Note one entry and return the names in it."""
        name, path, info, kind = posixpath.basename(relative), root / relative, None, "file"
        loose = _in_work(relative) and relative not in sessions.folders
        if (matches(relative, part.skip) or relative in _SIDE_FILES or not loose and name.startswith(TEMPORARY_PREFIXES)
                # Git refuses a reference with this ending, so below its folder that is always a lock.
                or relative.endswith(".lock") and any(relative.startswith(folder + "/") for folder in part.git)):
            return ()
        if loose and len(os.fsencode(path)) > longest:
            found[relative] = ("not_saved", _TOO_LONG)
            return ()
        try:
            info = path.lstat()
            if stat.S_ISDIR(info.st_mode):
                kind = "folder"
            elif relative in sessions.folders:
                refuse("something that is not a folder where a session's work belongs", relative)
            if reason := _unnameable(name):
                if not loose:
                    refuse(reason, relative)
                found[relative] = ("not_saved", reason)
            elif kind == "folder":
                names = sorted(os.listdir(path))
                os.lstat(os.path.join(path, "."))  # fails for a folder that can be listed but not entered
                found[relative] = None
                return names
            else:
                found[relative] = held(relative, path, info, loose)
        except OSError as error:
            if (isinstance(error, (FileNotFoundError, NotADirectoryError)) and (loose or relative.startswith(_TRANSCRIPTS))
                    or isinstance(error, FileNotFoundError) and info is None):
                return ()
            # Only a refused permission is an agent's doing; another fault may be a damaged disk.
            if (not isinstance(error, PermissionError) or not loose
                    or relative in sessions.files or relative in sessions.above):
                raise _incomplete(part.name, f"holds a {kind} that cannot be read", relative) from error
            found[relative] = ("not_saved", f"no permission to read the {kind}")
        return ()

    for place in part.places:
        for project in projects if "{project}" in place else ("",):
            start = place.replace("{project}", project)
            for parent in PurePosixPath(start).parents:
                if (root / parent).is_symlink():
                    refuse("a link or special file", parent)
            pending = [start]  # no recursion: a tree can be deeper than Python's stack
            while pending:
                relative = pending.pop()
                pending += (f"{relative}/{name}" for name in reversed(enter(relative)))
    if part.name == "expert_agents":
        for folder in sessions.folders:
            if folder.count("/") == 4 and folder not in found:
                found[folder] = ("not_saved", "the work folder is not there")
    return found


def empty_tree(folder):
    """``shutil.rmtree`` fails about 1,000 levels deep, which a session's work can be."""
    for parent, folders, names in os.walk(folder, topdown=False):
        for name in names:
            os.unlink(os.path.join(parent, name))
        for path in (os.path.join(parent, name) for name in folders):
            (os.unlink if os.path.islink(path) else os.rmdir)(path)


def _chats(held):
    """``None`` when the bytes are not a privacy file of version 1."""
    try:
        value = json.loads(held)
    except (ValueError, RecursionError):
        return None

    def text(value):
        return isinstance(value, str) and value

    if (isinstance(value, dict) and set(value) == {"version", "chats"} and type(value["version"]) is int and value["version"] == 1
            and isinstance(value["chats"], list) and all(
                isinstance(rule, dict) and set(rule) == {"chat_id", "aliases", "mode", "name"} and text(rule["chat_id"])
                and isinstance(rule["aliases"], list) and all(map(text, rule["aliases"]))
                and rule["mode"] in ("hidden", "send_only") and isinstance(rule["name"], str) for rule in value["chats"])):
        return len(value["chats"])


def _privacy(root):
    """``(bytes, number of chats, None)`` or ``(None, 0, why it cannot be saved)``; the reason is ``None`` without a file."""
    path, held, chats = root / PRIVACY, None, None
    try:
        linked = any(parent.is_symlink() for parent in path.parents if parent.is_relative_to(root) and parent != root)
        info = None if linked else private_files.stat_entry(path.parent, path.name)
        if linked or stat.S_ISLNK(info.st_mode):
            why = "is a link"
        elif info.st_size > _PRIVACY_LIMIT:
            why = "is too large"
        elif not private_files.is_private(info):
            why = "is not private"
        else:
            why, held = "is damaged", private_files.read_private_file(path, max_bytes=_PRIVACY_LIMIT)
            chats = _chats(held)
    except (FileNotFoundError, NotADirectoryError):
        return None, 0, None
    except (PermissionError, PrivateFileError):
        why = "cannot be read"
    except OSError as error:
        raise _fault("backup_incomplete", "whatsapp_privacy", "The WhatsApp chat privacy choices cannot be read", PRIVACY,
                     parts=[owner_name("whatsapp_privacy")]) from error
    return (None, 0, f"It {why}, so it could not be saved.") if chats is None else (held, chats, None)


def choices_lost(not_saved):
    return any(entry["path"] == PRIVACY for entry in not_saved)


def closed_file(root):
    return root / _below(PRIVACY)


def keep_closed(root, not_saved):
    """No reader accepts version 0, so WhatsApp stays off: lost choices must not read as "no rules"."""
    if choices_lost(not_saved):
        path = closed_file(root)
        private_files.make_private_folders(path.parent)
        with os.fdopen(private_files.create_file(path.parent, path.name), "wb") as output:
            output.write(canonical_bytes({"version": 0, "closed": (
                "The WhatsApp chat privacy choices could not be saved in the backup that was restored. WhatsApp stays off while "
                "this file is here.")}))


def closed_notice(path):
    return ("Your WhatsApp chat privacy choices were damaged when the backup was made. WhatsApp stays off until you "
            f"move the file {path} away. After that every chat is visible to the agent until you hide it again.")


def require_needed(paths):
    for part in SAVED:
        # An installation with a receipt is started with a command that names its extension selection.
        listed = part.name == "settings" and (paths.instance_root / "config/initialization-receipt.json").is_file()
        for place in (*part.needed, *(["config/extensions.json"] if listed else ())):
            if not (paths.instance_root / place).exists():
                raise _incomplete(part.name, "is missing", place)


def _regular(path):
    try:
        return stat.S_ISREG(path.lstat().st_mode)
    except (FileNotFoundError, NotADirectoryError):
        return False


class _Capture:
    def __init__(self, root, own):
        self.root, self.own = root, own  # ``own``: Qorqbot's own files in the work folders
        self.files, self.folders, self.links, self.again, self.not_saved = [], [], [], [], {}

    def leave_out(self, path, reason):
        named = shown(path)
        self.not_saved[path] = {"path": named[:200] if reason == _TOO_LONG else named, "reason": reason,
                                "kind": "special" if reason in _SPECIAL else "file"}

    def unreadable(self, path, error):
        if not isinstance(error, PermissionError) or path in self.own:
            raise _incomplete("expert_agents", "holds a file that cannot be read", path) from error
        self.leave_out(path, "no permission to read the file")

    def note(self, part, path, size, mode, digest, **more):
        self.files.append({"part": part, "path": path, "size": size, "mode": mode, "sha256": digest, **more})

    def add(self, path, size, mode, content):
        info = tarfile.TarInfo(path)
        info.size, info.mode = size, mode
        source = _Source(content)
        self.tar.addfile(info, source)
        return source

    def add_bytes(self, part, path, content):
        self.note(part, path, len(content), 0o600, self.add(path, len(content), 0o600, io.BytesIO(content)).sha256.hexdigest())

    def add_link(self, part, path, target):
        info = tarfile.TarInfo(path)
        info.type, info.linkname = tarfile.SYMTYPE, target
        self.tar.addfile(info)
        self.links.append({"part": part, "path": path, "target": target})

    def add_file(self, part, path, look):
        size, _, _, mode, digest = look
        try:
            content = (self.root / path).open("rb")
        except OSError as error:
            raise _changed(part, path) from error
        with content:
            source = self.add(path, size, mode, content)
        if source.held != size:
            raise _changed(part, path) from source.error
        self.note(part, path, size, mode, digest)

    def add_growing(self, part, path, look):
        """A file that is not saved as it was looked at is taken out again and tried once more."""
        size, _, number, mode, digest = look
        try:
            content = _open_unchanged(self.root / path, number) if digest else None
        except OSError as error:
            return self.unreadable(path, error)
        if content:
            position, offset = self.stream.tell(), self.tar.offset
            with content:
                source = self.add(path, size, mode, content)
                whole = (source.held == size and source.sha256.hexdigest() == digest
                         and os.fstat(content.fileno()).st_size == size)
            if whole:
                return self.note(part, path, size, mode, digest)
            self.stream.seek(position)
            self.stream.truncate()
            self.tar.offset = offset
            self.tar.members.pop()
            if source.error:
                return self.unreadable(path, source.error)
        self.again.append(path)

    def try_again(self, copy, check):
        # Agents' files share these limits. Qorqbot's own are few and small, and are tried also when they are used up.
        tries, room = AGAIN_FILES, AGAIN_BYTES
        for path in self.again:
            check()
            source, own, result = self.root / path, path in self.own, None
            try:
                if own or tries:
                    result = _second_try(source, copy, float("inf") if own else room)
                if result is None and own and os.path.isdir(self.root / "/".join(path.split("/")[:5])) and not _regular(source):
                    raise _incomplete("expert_agents", "lost a file of Qorqbot's own", path)
            except _NotWritten as error:
                raise error.__cause__
            except OSError as error:
                self.unreadable(path, error)
                continue
            if not own:
                tries = max(tries - 1, 0)
            if result is None:
                # Named is the topmost folder that is gone, or else the file.
                gone = [folder for folder in map(str, PurePosixPath(path).parents)
                        if _grows(folder) and not os.path.lexists(self.root / folder)]
                self.leave_out(gone[-1] if gone else path, _CHANGED)
                continue
            size, mode, digest = result
            if not own:
                room -= size
            with copy.open("rb") as content:
                source = self.add(path, size, mode, content)
            if source.held != size:
                raise source.error or OSError("unexpected end of data")
            self.note("expert_agents", path, size, mode, digest)
        copy.unlink(missing_ok=True)


def _rights(folder):
    try:
        return {"mode": private_files.mode_of(folder.lstat())}
    except (FileNotFoundError, NotADirectoryError):
        return {}


def _data_version(connection):
    return connection.execute("PRAGMA data_version").fetchone()[0]


def _copy_store(connection, target):
    os.close(private_files.create_file(target.parent, target.name))
    with closing(sqlite3.connect(target)) as copy:
        connection.backup(copy)


def capture(paths, database, destination, projects, check, *, full=False):
    """``projects`` are folders below the installation folder. What changes meanwhile is named in ``not_saved`` where that is
    normal (``_grows``); elsewhere it refuses the backup."""
    root = paths.instance_root
    with (Store(paths.agentic_runtime).lock(exclusive=False, timeout=10), history_for(database, paths).locked(),
          ExitStack() as opened):
        watched = {}
        for part, store in ((part.name, store) for part in SAVED for store in part.stores):
            if _regular(root / store):
                try:
                    connection = opened.enter_context(closing(sqlite3.connect((root / store).as_uri() + "?mode=ro", uri=True)))
                    watched[store] = connection, _data_version(connection)
                except sqlite3.Error as error:
                    raise _incomplete(part, "holds a store that cannot be read", store) from error
        running = _open_sessions(paths)
        index, rows, conversations = _index(paths)
        sessions = _sessions(rows)
        looks = {part.name: _look(paths, part, projects, sessions) for part in SAVED}
        # A session opened since then has a folder, and no entry in the list that is saved.
        rows_now, known = _index(paths)[1], {row["id"] for row in rows}
        new = [_session_folder(row) for row in rows_now if row["id"] not in known]
        looks["expert_agents"] = {path: look for path, look in looks["expert_agents"].items() if not _below_one(path, new)}
        destination.mkdir(mode=0o700)
        (destination / _STORES).mkdir(mode=0o700)
        saver = _Capture(root, sessions.files)
        for folder in new:
            saver.leave_out(folder, _CHANGED)
        choices, hidden, lost = privacy = _privacy(root)
        if lost:
            saver.leave_out(PRIVACY, lost)
        with (destination / _ARCHIVE).open("xb") as saver.stream:
            private_files.set_private(saver.stream.name)
            with tarfile.open(fileobj=saver.stream, mode="w:", format=tarfile.PAX_FORMAT) as saver.tar:
                for part, path, look in ((part, *entry) for part in SAVED for entry in looks[part.name].items()):
                    check()
                    if path in (_INDEX, _FOUND):
                        continue  # saved below as they were read
                    if look is None:
                        saver.folders.append({"part": part.name, "path": path, **_rights(root / path)})
                    elif look[0] == "not_saved":
                        saver.leave_out(path, look[1])
                    elif look[0] == "link":
                        saver.add_link(part.name, path, look[1])
                    elif path in part.stores:
                        copy = destination / _STORES / (part.name + ".sqlite3")
                        try:
                            _copy_store(watched[path][0], copy)
                        except (KeyError, sqlite3.Error) as error:
                            raise _incomplete(part.name, "holds a store that cannot be copied", path) from error
                        saver.note(part.name, path, copy.stat().st_size, look[3], _digest(copy), store=True)
                    else:
                        (saver.add_growing if _grows(path) else saver.add_file)(part.name, path, look)
                for part, path, content in (("expert_agents", _INDEX, index), ("expert_agents", _FOUND, conversations),
                                            ("whatsapp_privacy", PRIVACY, choices)):
                    if content is not None:
                        saver.add_bytes(part, path, content)
                saver.try_again(destination / "again", check)
            saver.stream.flush()
            os.fsync(saver.stream.fileno())
        for part in SAVED:
            before, now = looks[part.name], _look(paths, part, projects, sessions, hashes=False)
            fixed, fixed_now = ({path: look for path, look in looked.items() if not _grows(path) and path not in (_INDEX, _FOUND)}
                                for looked in (before, now))
            if (fixed != fixed_now or part.name == "whatsapp_privacy" and _privacy(root) != privacy
                    or any(_data_version(watched[store][0]) != watched[store][1] for store in part.stores if store in watched)):
                raise _changed(part.name)
            appeared = None
            # By name after name, what lies below a folder follows it at once: the folder alone is named.
            for path in sorted(filter(_grows, now.keys() - before.keys()), key=lambda path: path.split("/")):
                if not _below_one(path, new) and not (appeared and path.startswith(appeared + "/")):
                    appeared, look = path, now[path]
                    saver.leave_out(path, look[1] if look and look[0] == "not_saved" else _CHANGED)
        running |= _open_sessions(paths)
    manifest = SourceManifest({
        "schema_version": 1, "importer_version": "1", "source_root": str(root), "projects": [], "files": saver.files,
        "folders": saver.folders, "links": saver.links, "archive_sha256": _digest(destination / _ARCHIVE)})
    atomic_write(destination / _MANIFEST, canonical_bytes(manifest.data) + b"\n")
    _fsync_directory(destination)
    contents = {}
    for part in SAVED:
        sizes = [item["size"] for item in saver.files if item["part"] == part.name]
        used = sizes or any(item["part"] == part.name for item in saver.links)
        contents[part.name] = {**({"state": "saved", "files": len(sizes), "bytes": sum(sizes)} if used else {"state": "not_used"}),
                               "name": part.owner}
    contents["expert_agents"]["links_outside"] = sum(_leaves_its_session(item["path"], item["target"]) for item in saver.links)
    if lost or not hidden:
        contents["whatsapp_privacy"] = {"state": "not_saved"} if lost else {"state": "none", "note": "No WhatsApp chat is hidden."}
        contents["whatsapp_privacy"]["name"] = owner_name("whatsapp_privacy")
    working = {_session_folder(row): row["name"] or "Untitled" for row in (*rows, *rows_now) if row["uuid"] in running}
    return {"installation": _digest(destination / _MANIFEST), "contents": contents,
            "left_out": left_out(full=full, privacy=contents["whatsapp_privacy"]["state"] == "saved"),
            "not_recognised": survey(paths),
            "not_saved": sorted(saver.not_saved.values(), key=lambda entry: entry["path"]),
            "working": [{"name": name, "folder": folder, "not_saved": sum(_below_one(path, [folder]) for path in saver.not_saved)}
                        for folder, name in sorted(working.items())]}


def _below(path):
    """Where a place lies below a restored ``operations`` folder."""
    first, *rest = PurePosixPath(path).parts
    return PurePosixPath(*rest) if first == "operations" else PurePosixPath("installation-parts", path)


def _covers(part, path):
    names = path.split("/")
    for place in part.places:
        wanted = place.split("/")
        if wanted[0] == "{project}":
            if names[:2] == ["operations", "projects"] and any(
                    names[start:start + len(wanted) - 1] == wanted[1:] for start in range(3, len(names))):
                return True
        elif _match(names[:len(wanted)], wanted):
            return True
    return False


def _check_manifest(manifest):
    parts, kinds = {part.name: part for part in SAVED}, {}
    for kind, item in ((kind, item) for kind in ("files", "folders", "links") for item in manifest[kind]):
        path, part = item["path"], parts.get(item["part"])
        try:
            _relative(path)
        except AuthorityError as error:
            raise _unrestorable(path, "a path that is not allowed") from error
        retired = item["part"] == "settings" and path in _RETIRED_SETTINGS
        if part is None or not (_covers(part, path) or retired) or item.get("store") and path not in part.stores:
            raise _unrestorable(path, "a path that no saved part has")
        if path in kinds:
            raise _unrestorable(path, "a path that is there twice")
        if kind == "folders" and "mode" in item and (type(item["mode"]) is not int or not 0 <= item["mode"] <= 0o777):
            raise _damaged(item["part"])
        if kind == "links" and (not _in_work(path) or not item["target"] or "\0" in item["target"]):
            raise _unrestorable(path, "a link outside the work of expert sessions")
        kinds[path] = kind
    leaf = None
    for names in sorted(path.split("/") for path in kinds):  # what lies below a path follows it at once
        if leaf and names[:len(leaf)] == leaf:
            raise _unrestorable("/".join(names), "a path below a file or a link")
        if kinds["/".join(names)] != "folders":
            leaf = names


def _check_archive(archive, manifest, changed):
    """``changed``: the archive's bytes are not the ones that were written."""
    order = [part.name for part in SAVED]
    links = {item["path"]: (item["part"], ("link", item["target"])) for item in manifest["links"]}
    expected = {item["path"]: (item["part"], item["sha256"]) for item in manifest["files"] if not item.get("store")} | links
    held, extra = {}, []
    try:
        with tarfile.open(archive, "r:") as source:
            for member in source:
                holds = (("link", member.linkname) if member.issym() else
                         hashlib.file_digest(source.extractfile(member), "sha256").hexdigest() if member.isfile() else None)
                if member.name not in expected or member.name in held or holds is None:
                    extra.append(member.name)
                held[member.name] = holds
    except tarfile.TarError:
        if not changed:
            raise
    for path, (part, holds) in links.items():
        if held.get(path) != holds:
            raise _damaged(part, path)
    wrong = [order.index(part) for path, (part, holds) in expected.items() if held.get(path) != holds]
    if wrong:
        raise _damaged(order[min(wrong)])
    if extra:
        raise _unrestorable(extra[0], "an archive member that the manifest does not name")
    if changed:
        raise _damaged(FOLDER)


def verify(directory, expected, copy_for_check):
    """``expected`` is the manifest's digest. ``copy_for_check(path, sha256, folder)`` gives a private copy of a store to open."""
    if directory.is_symlink() or not _regular(directory / _MANIFEST) or _digest(directory / _MANIFEST) != expected:
        raise _damaged(FOLDER)
    data = json.loads((directory / _MANIFEST).read_text(encoding="utf-8"))
    _check_manifest(data)  # before the shared check, which does not name the path that it refuses
    manifest = SourceManifest(data).to_dict()
    archive, stores = directory / _ARCHIVE, [item for item in manifest["files"] if item.get("store")]
    if not _regular(archive):
        archived = {item["part"] for item in manifest["files"] if not item.get("store")}
        raise _damaged(next((part.name for part in SAVED if part.name in archived), FOLDER))
    _check_archive(archive, manifest, _digest(archive) != manifest["archive_sha256"])
    for item in stores:
        part, store = item["part"], directory / _STORES / (item["part"] + ".sqlite3")
        if store.parent.is_symlink() or not _regular(store) or _digest(store) != item["sha256"]:
            raise _damaged(part)
        with private_files.temporary_folder(prefix="qorqut-backup-verify-") as folder:
            copy, cause = copy_for_check(store, item["sha256"], Path(folder)), None
            try:
                with closing(sqlite3.connect(copy)) as connection:
                    state = connection.execute("PRAGMA integrity_check").fetchone()[0]
            except sqlite3.Error as error:
                state, cause = None, error
            if state != "ok":  # with the bytes that the manifest names, so this is no later damage
                raise DomainError("storage_error", f"The store of the part {part} fails its check",
                                  details={"part": part}) from cause
    return manifest


def place(directory, manifest, destination):
    """Returns ``{path below destination: mode}``: the caller sets these when nothing more is written."""
    def unlike(item, message, **details):
        return DomainError("invalid_restore", message, details={"part": item["part"], **details})

    def target(item):
        return destination / _below(item["path"])

    def put(item, content):
        path = target(item)
        if path.exists():  # a registered file, already there from the authored files
            if _digest(path) != item["sha256"]:
                raise unlike(item, "A restored file differs between two components of the backup")
            return
        private_files.make_private_folders(path.parent)
        with os.fdopen(private_files.create_file(path.parent, path.name), "wb") as output:
            shutil.copyfileobj(content, output)
            output.flush()
            os.fsync(output.fileno())
        private_files.set_private(path, mode=item["mode"])

    # One level at a time: making the missing folders above a deep one in one call would recurse.
    for item in sorted(manifest["folders"], key=lambda item: item["path"]):
        private_files.make_private_folders(target(item))
    files = {item["path"]: item for item in manifest["files"]}
    with tarfile.open(directory / _ARCHIVE, "r:") as archive:
        for member in archive:
            if member.isfile():
                put(files[member.name], archive.extractfile(member))
    for item in files.values():
        if item.get("store"):
            with (directory / _STORES / (item["part"] + ".sqlite3")).open("rb") as content:
                put(item, content)
    for item in files.values():
        if _digest(target(item)) != item["sha256"]:
            raise unlike(item, "A restored file does not match the backup")
    # Links come last, so that nothing is ever written through one.
    for item in manifest["links"]:
        path = target(item)
        private_files.make_private_folders(path.parent)
        try:
            private_files.make_link(item["target"], path)
        except FileExistsError as error:
            name = shown(item["path"])
            raise unlike(item, f"Something is already where a link belongs: {name}", path=name) from error
    # Locks are not saved, and the Agentic module opens no state without its lock file.
    os.close(private_files.create_file(destination / ".runtime" / "agentic", LOCK_NAME))
    return {_below(item["path"]).as_posix(): item["mode"] for item in manifest["folders"]
            if "mode" in item and item["path"] != "operations"}


def described(metadata):
    """Format 2 cannot say what it lacks."""
    if metadata["schema_version"] == 3:
        return {**metadata, "complete": True}
    return {**metadata, "complete": False, "contents": {part.name: {"state": "missing", "name": part.owner} for part in SAVED},
            "left_out": left_out(), "not_recognised": [], "not_saved": [], "working": []}
