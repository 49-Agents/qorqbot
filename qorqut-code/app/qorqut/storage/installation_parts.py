"""Every stored place of an installation: what a backup saves, what it leaves out and why.

All places are written below the installation folder, with ``/``. A ``*`` matches within one name, never a ``/``.
"""
from collections import Counter
from contextlib import closing, contextmanager, ExitStack, nullcontext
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
from qorqut.expert_agents.store import FOUND_FILE, INDEX_FILE, LOCK_FILE, SESSION_FILE, WORK_DIRECTORY, SessionStore
from qorqut.managed_runtime.state import LOCK_FILE as HOST_LOCK_FILE, lock_held
from qorqut.migration.authority import AuthorityError
from qorqut.migration.snapshots import SourceManifest, _digest, _fsync_directory, _relative
from qorqut.operations_history.composition import history_for

FOLDER = "installation"
_MANIFEST, _ARCHIVE, _STORES = "manifest.json", "files.tar", "stores"


class Part(NamedTuple):
    name: str
    places: tuple
    needed: tuple = ()  # places without which a start fails
    stores: tuple = ()  # files that are SQLite stores, copied with the backup API
    skip: tuple = ()    # never copied: access keys, locks, sockets and process records
    git: tuple = ()     # Git folders, whose lock files are not copied
    reason: str = ""    # set for a part that is left out on purpose
    what_to_do: str = ""
    owner: str = ""     # the part's name as the owner reads it; only a test may leave it empty


_RUNTIME = "operations/.runtime/"
_WORK = "operations/expert-agents/work/*/*/"  # one session's work folder: class, then session
# The archived conversations of the expert sessions, one folder per provider and conversation; it grows as they do.
_TRANSCRIPTS = "operations/expert-agents/transcripts"
_INDEX = f"operations/expert-agents/{INDEX_FILE}"
# The conversations Qorqbot found on disk: saved as read, like the list, and never a work folder of its own.
_FOUND = f"operations/expert-agents/{FOUND_FILE}"
_HOSTS = _RUNTIME + "expert-agents"  # one folder per open session, for its host's process
# The owner's choices of WhatsApp chats that agents must not read, and the bound of the extension's reader.
PRIVACY = "private/extensions/whatsapp/privacy.json"
_PRIVACY_LIMIT = 256 * 1024
_NO_CHAT = "No WhatsApp chat is hidden."
# What a restore puts where choices were that could not be saved. Both readers refuse version 0.
_CLOSED = canonical_bytes({"version": 0, "closed": "The WhatsApp chat privacy choices could not be saved in the backup "
                                                   "that was restored. WhatsApp stays off while this file is here."})
_SESSION_KEYS = (_WORK + ".expert/credential", _WORK + ".mcp.json", _WORK + ".codex/config.toml")
_OWN_LOCKS = (_RUNTIME + "agentic/authoring.lock", "operations/expert-agents/index.lock",
              _RUNTIME + "dashboard-preferences/*.lock")
# Left over from sharing a Windows Edge tab, which is gone. Not saved any more, but a backup made before may hold them.
_RETIRED_SETTINGS = ("config/windows-edge-browser-agent", "config/windows-edge-default-agent")

SAVED = (
    Part("agentic", ("operations/agentic",), needed=("operations/agentic",), git=("operations/agentic/.git",),
         owner="Agents' instructions"),
    Part("agentic_state", (_RUNTIME + "agentic",), needed=(_RUNTIME + "agentic",),
         stores=(_RUNTIME + "agentic/state.sqlite3",), skip=_OWN_LOCKS, owner="Agents' instructions"),
    Part("settings", ("config/agentic-layer.json", "config/agentic-layer-history", "config/extensions.json",
                      "config/initialization-receipt.json", "config/global-agent-workspaces.json",
                      "config/operational-timezone", "config/own-client-homes", "config/installation.json",
                      "config/backup.json"),
         needed=("config/agentic-layer.json",), owner="Settings"),
    Part("history", (_RUNTIME + "history.git", _RUNTIME + "history-status.json"), needed=(_RUNTIME + "history.git",),
         git=(_RUNTIME + "history.git",), owner="History of changes"),
    Part("operations_git", ("operations/.git",), git=("operations/.git",), owner="History of changes"),
    Part("extension_folders", ("extensions",), skip=("extensions/telegram",), owner="Extensions"),
    Part("extension_guidance", ("operations/extensions",), owner="Extensions"),
    Part("expert_agents", ("operations/expert-agents",), skip=(*_SESSION_KEYS, *_OWN_LOCKS, _TRANSCRIPTS + "/*/*/.lock"),
         owner="Expert agents and their work"),
    Part("context_questions", (_RUNTIME + "context-questions.sqlite3",),
         stores=(_RUNTIME + "context-questions.sqlite3",), owner="Context"),
    Part("overseer_archive", (_RUNTIME + "overseer/archive",),
         stores=(_RUNTIME + "overseer/archive/capture-index.sqlite3",), owner="Overseer archive"),
    Part("preferences", (_RUNTIME + "dashboard-preferences", _RUNTIME + "context-filing.json",
                         _RUNTIME + "connector-gate-used.json", _RUNTIME + "moved-files.json"),
         skip=_OWN_LOCKS, owner="Dashboard preferences"),
    # ``{project}`` is each registered project's folder, from the database.
    Part("retired_archives", ("operations/.qorqut/legacy", "{project}/.qorqut/legacy"),
         owner="Archives of older versions"),
    Part("whatsapp_privacy", (PRIVACY,), owner="WhatsApp chat privacy choices"),  # read on its own, by ``_privacy``
)

LEFT_OUT = (
    Part("project_code", ("{project}/code", "{project}/.git"),
         reason="A nightly backup does not hold project code: it can be very large.",
         what_to_do="Use a full backup, or keep the code in its own repository.", owner="Project code"),
    Part("database_copies", ("extension-backups",),
         reason="Old full copies of the database, made before an extension's tables were created.",
         what_to_do="Nothing: the extension's tables are in the saved database.", owner="Old copies of the database"),
    Part("project_backups", (_RUNTIME + "project-backups",),
         reason="Copies of a project's own outside database, made by their own routine.",
         what_to_do="The routine makes new copies.", owner="Backups of project databases"),
    Part("owner_token", ("config/owner-token",), reason="The owner token is not saved.",
         what_to_do="The restore writes a new one.", owner="Owner token"),
    Part("connections", ("private/extensions", "private/slack", "private/whatsapp*", "private/mail-engine",
                         "config/calendar.json", "config/treg-key", "config/openrouter-key",
                         "config/whatsapp-personal.json", "config/telegram.json"),
         reason="The sign-ins of your connections are not saved.", what_to_do="Connect each one again.",
         owner="Sign-ins of your connections"),
    # The rows below keep apart what the connections' sign-ins row would otherwise hide.
    Part("whatsapp_messages", ("private/extensions/whatsapp/data/messages.sqlite3",
                               "private/extensions/whatsapp/data/messages.sqlite3-wal",
                               "private/extensions/whatsapp/data/messages.sqlite3-shm"),
         reason="The messages that Qorqbot received from WhatsApp are not saved. Most of them are normally still on "
                "your phone.",
         what_to_do="Link WhatsApp again. Qorqbot may then get only a part of the older messages.",
         owner="Received WhatsApp messages"),
    Part("mail_and_whatsapp_records", ("private/extensions/mail", "private/extensions/whatsapp/data/outbox",
                                       "private/mail-engine"),
         reason="The record of mail changes made by agents, and the WhatsApp files that wait for your approval, are not "
                "saved.",
         what_to_do="Sent mails and drafts are in your mailbox. If a mail change was unfinished, check it there. Propose "
                    "a waiting file again.",
         owner="Records of mail and WhatsApp actions"),
    Part("treg_price_limit", ("private/extensions/treg/settings.json",),
         reason="If you set a lower price limit for treg lookups, it is not saved. After you connect treg again, the "
                "limit is 1.00 US dollar for one lookup until you set it.",
         what_to_do="Set your limit again right after you connect treg.", owner="treg price limit"),
    Part("sign_ins", (_RUNTIME + "account.json",), reason="Your Qorqbot sign-in is not saved.",
         what_to_do="Sign in again.", owner="Your Qorqbot sign-in"),
    Part("session_keys", _SESSION_KEYS, reason="The access keys of expert agents are not saved.",
         what_to_do="Qorqbot makes new ones when a session opens.", owner="Access keys of expert agents"),
    Part("client_homes", ("home",), reason="The sign-in and session files of Claude Code and Codex hold sign-ins.",
         what_to_do="Sign in again.", owner="Sign-ins of Claude Code and Codex"),
    Part("agent_trust", (_RUNTIME + "agent-trust.json",),
         reason="A consent should be given again on a new computer.", what_to_do="Qorqbot asks.",
         owner="Your consent for agent programs"),
    Part("message_spool", ("extensions/telegram",), reason="Old messages must not be sent again.",
         what_to_do="Nothing.", owner="Waiting Telegram messages"),
    Part("earlier_backups", (_RUNTIME + "backups", "restore-replaced"), reason="Not part of the state.",
         what_to_do="Keep them where they are.", owner="Earlier backups"),
    Part("logs", ("logs",), reason="Not part of the state.", what_to_do="Nothing.", owner="Logs"),
    Part("programs", (_RUNTIME + "chrome", "run", "runtime"), reason="Downloaded or running programs.",
         what_to_do="Qorqbot installs them again.", owner="Downloaded programs"),
    Part("browser_profiles", (_RUNTIME + "agent-browsers", _RUNTIME + "browser-turns",
                              _RUNTIME + "browser-surfaces.json", _RUNTIME + "sign-ins.json",
                              "config/browser-desktops", "{project}/browser"),
         reason="Browser profiles hold web sign-ins.", what_to_do="Sign in again.", owner="Browser profiles"),
    Part("caches", (_RUNTIME + "agentic-verified", _RUNTIME + "trace.sqlite3*", _RUNTIME + "history-files.json",
                    _RUNTIME + "context-search.sqlite3*", "operations/exports", "{project}/exports"),
         reason="Made again by the product.", what_to_do="Nothing.", owner="Search indexes and exports"),
    Part("runtime_state", (_RUNTIME + "locks", _RUNTIME + "staging", _RUNTIME + "managed-agents",
                           _RUNTIME + "instance-lifetime.lock", _RUNTIME + "history.lock",
                           # Left over from retired workflow attention in existing installations.
                           _RUNTIME + "attention-workflow-context.*",
                           _RUNTIME + ".history-init-*", _RUNTIME + "restore-incomplete.json*",
                           _RUNTIME + "maintenance-gate.json",
                           _RUNTIME + "restore-placed.json",
                           "config/agentic-copy-identity.json", "config/extension-install.json",
                           "config/extension-change.json", "config/.agentic-layer.pending",
                           _HOSTS, _RUNTIME + "oncall", *_OWN_LOCKS, *_RETIRED_SETTINGS),
         reason="Belongs to the running process or to the old folders.", what_to_do="Nothing.",
         owner="Files of the running Qorqbot"),
    Part("overseer_worktrees", ("operations/.agentic-worktrees", _RUNTIME + "agentic-worktrees"),
         reason="Half-finished applications.", what_to_do="Nothing.", owner="Unfinished Overseer work"),
)

# Names of the parts that are not rows of the table above: the database and the Context are saved with it, the
# registered documents and project files with the authored files, and the project code only in a full backup.
OUTSIDE = {"database": "Database", "context": "Context", "documents": "Documents and project files",
           "project_code": "Project code"}


def owner_name(part):
    """The name that the owner reads for a part, by its internal name."""
    for row in (*SAVED, *LEFT_OUT):
        if row.name == part:
            return row.owner
    return OUTSIDE[part]


# The fixed texts that the owner reads when no part is the cause of a failed backup; each cause has its own.
FINISH_EXTENSION = ("An extension change is unfinished. Start Qorqbot to finish it, then make the backup again.")
INTERRUPTED_INSTRUCTION = ("An instruction change was interrupted. Stop Qorqbot and start it again. If the start is "
                           "refused, its message names the command that repairs it.")
SOMETHING_CHANGED = "Something changed while the backup was made. Make the backup again."
CHANGE_NOT_FINISHED = "A file change is not finished yet. Make the backup again in a few minutes."
DISK_FULL = ("There is not enough free space for the backup. Check the disk where the backups are kept and the system "
             "disk. Free some space on the full one, then make the backup again.")
RESTIC_DID_NOT_FINISH = "The program that stores the full backup did not finish. Make the backup again."

# What the database, the authored files and the Context components of a backup already hold.
ALREADY_SAVED = (
    *(_RUNTIME + name for name in ("operations.sqlite3*", "browser-session.key*", "maintenance", "artifacts", "context")),
    *("operations/" + name for name in (".env", "CLAUDE.md", "README.md", ".gitignore", ".gitattributes", "context",
                                        "context-graph", "files", "agents", "learnings", "routines", "projects",
                                        "notes")),
)

# SQLite's backup API reads these together with their store, so they are never copied on their own.
_SIDE_FILES = tuple(store + suffix for part in SAVED for store in part.stores for suffix in ("-wal", "-shm", "-journal"))
_PLACES = (*ALREADY_SAVED, *_SIDE_FILES, *(place for part in (*SAVED, *LEFT_OUT) for place in part.places))


def _match(relative, pattern):
    names, wanted = relative.split("/"), pattern.split("/")
    return len(names) == len(wanted) and all(map(fnmatchcase, names, wanted))


def matches(relative, patterns):
    return any(_match(relative, pattern) for pattern in patterns)


def _skipped(relative, part):
    # Git refuses a reference that ends in ``.lock``, so below a Git folder that ending is always a lock file.
    return (matches(relative, part.skip) or relative in _SIDE_FILES
            or relative.endswith(".lock") and any(relative.startswith(folder + "/") for folder in part.git))


def _leads_to_a_place(relative):
    """Whether ``relative`` is a folder on the way to a place that a row knows."""
    depth = relative.count("/") + 1
    return any(place.count("/") >= depth and _match(relative, "/".join(place.split("/")[:depth])) for place in _PLACES)


def survey(paths):
    """The entries that no row knows. It goes down only into folders on the way to a known place, reads names only and
    opens no file."""
    unknown = []

    def look(folder):
        for name in os.listdir(paths.instance_root / folder):
            relative = f"{folder}/{name}" if folder else name
            path = paths.instance_root / relative
            if name.startswith(TEMPORARY_PREFIXES) or matches(relative, _PLACES):
                continue
            if _leads_to_a_place(relative) and path.is_dir() and not path.is_symlink():
                look(relative)
            else:
                unknown.append(shown(relative))

    look("")
    return sorted(unknown)


def left_out(*, full=False, privacy=False):
    """The parts that are left out on purpose, as a result names them. A full backup holds the project code.
    ``privacy`` says that the WhatsApp chat privacy choices are saved."""
    saved = {"connections": " Your WhatsApp chat privacy choices are saved."} if privacy else {}
    return [{"part": part.name, "name": part.owner, "reason": part.reason + saved.get(part.name, ""),
             "what_to_do": part.what_to_do}
            for part in LEFT_OUT if not (full and part.name == "project_code")]


UNKNOWN_NAMED = 5


_CHANGED = "It changed while the backup was made."
# How long the second try may go on, for all files of the work folders together that changed during the copy.
AGAIN_FILES, AGAIN_BYTES = 1000, 64 * 1024 * 1024
_NO_NAME = "Untitled"  # what the dashboard shows for a session without a name


def omissions_message(unknown, not_saved, listed_by, working=()):
    """What the owner reads when a saved backup lacks something, or may not fit together, or ``None``. ``unknown``,
    ``not_saved`` and ``working`` are a result's ``not_recognised``, ``not_saved`` and ``working``. ``listed_by`` says
    where the whole list is, for example ``"The job's result"``."""
    said = []
    if unknown:
        named = ", ".join(unknown[:UNKNOWN_NAMED])
        if len(unknown) > UNKNOWN_NAMED:
            named += f" and {len(unknown) - UNKNOWN_NAMED} more"
        said.append("these entries are not in it, because Qorqbot does not know them: "
                    f"{named}. Keep your own copy of them.")
    lost = [entry["reason"] for entry in not_saved if entry["path"] == PRIVACY]
    others = [entry for entry in not_saved if entry["path"] != PRIVACY]
    causes = Counter("no permission" if entry["reason"].startswith("no permission") else
                     "changed while the backup was made" if entry["reason"] == _CHANGED else entry["reason"]
                     for entry in others if entry["kind"] == "file")
    count = sum(causes.values())
    if count:
        counted = "1 file or folder in the work of expert sessions is" if count == 1 else (
            f"{count} files or folders in the work of expert sessions are")
        said.append(f"{counted} not in it: " + ", ".join(f"{cause} ({n})" for cause, n in causes.most_common()) + ".")
    special = len(others) - count
    if special:
        said.append("1 special file, such as a socket, is not in it; no backup can hold it." if special == 1 else
                    f"{special} special files, such as sockets, are not in it; no backup can hold them.")
    said += ("your WhatsApp chat privacy choices are not in it. Their file " + reason.removeprefix("It ")
             for reason in lost)
    sentences = []
    if said:
        listed = f" {listed_by} lists {'it' if len(not_saved) == 1 else 'them all'}." if not_saved else ""
        sentences.append("The backup is saved, but " + " Also, ".join(said) + listed)
    for session in working:
        sentences.append(f'The expert session "{shown(session["name"])}" was working while this backup was made. '
                         "Files in its folder may not fit together.")
        if session["not_saved"]:
            sentences.append("1 of its files was not saved." if session["not_saved"] == 1 else
                             f"{session['not_saved']} of its files were not saved.")
    return " ".join(sentences) or None


def for_the_owner(left_out):
    """The rows of a result's ``left_out`` that the owner has something to do for. The others are made again by themselves."""
    return [row for row in left_out if not row["what_to_do"].startswith(("Nothing", "Qorqbot ", "The "))]


def _incomplete(part, message, path=None, **options):
    """Name the part, for the card and for the owner, and when one file is the cause its path below the installation
    folder. Never content."""
    details = {"part": part, "parts": [owner_name(part)]}
    if path is not None:
        path = shown(path)
        message, details["path"] = f"{message}: {path}", path
    return DomainError("backup_incomplete", message, details=details, **options)


def _changed(part, path=None):
    """No part is the cause: something changed during the copy, so the owner reads one fixed text and no name."""
    details = {"part": part, "owner_message": SOMETHING_CHANGED}
    message = f"The part {part} changed while it was captured"
    if path is not None:
        path = shown(path)
        message, details["path"] = f"{message}: {path}", path
    return DomainError("backup_incomplete", message, details=details, retryable=True)


def _in_work(relative):
    """Whether ``relative`` is below ``expert-agents/work``, at any level. Agents write there: each in its session's
    folder, ``work/<class>/<session>/``, and also beside and above it."""
    names = relative.split("/")
    return len(names) > 3 and names[:3] == ["operations", "expert-agents", "work"]


def _in_transcripts(relative):
    """Whether ``relative`` is below ``expert-agents/transcripts``: the archive of the expert conversations, which grows
    while the service records them, so a file of it is saved whole or named rather than stopping the backup."""
    names = relative.split("/")
    return len(names) > 3 and names[:3] == ["operations", "expert-agents", "transcripts"]


def shown(name):
    """``name`` as a result or a message writes it: bytes that are not UTF-8 and unprintable characters written out."""
    text = name.encode("utf-8", "surrogateescape").decode("utf-8", "backslashreplace")
    return "".join(c if c.isprintable() else c.encode("unicode_escape").decode("ascii") for c in text)


def _unnameable(name):
    """Why a file name cannot be written into a manifest, or ``None``."""
    try:
        name.encode("utf-8")
    except UnicodeEncodeError:
        return "a name that is not valid UTF-8"
    return "a name with a backslash" if "\\" in name else None


def _longest_path(root):
    """The longest path, in bytes, that is saved from a session's work folder. A restore first builds in a folder with a
    longer name, so 512 bytes of the system's own limit are kept free."""
    # Windows has no ``pathconf``; its long paths end at 32,767 characters.
    return (os.pathconf(root, "PC_PATH_MAX") if hasattr(os, "pathconf") else 32767) - 512


# What Qorqbot itself keeps in a session's work folder, apart from the files with keys.
_OWN_FILES = (session_files.AGENTS_FILE, session_files.CLAUDE_FILE, session_files.CLAUDE_SETTINGS,
              session_files.CODEX_HOOKS, session_files.LAUNCH_SETTINGS, SESSION_FILE)
_SPECIAL = ("a socket", "a pipe", "a device")


INDEX_WAIT = 10.0  # seconds, as long as the capture waits for the authoring lock: writes are closed meanwhile


@contextmanager
def _list_locked(root):
    """The lock of the list of sessions, which ``SessionStore`` waits for without end, taken within ``INDEX_WAIT``."""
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
    """The list of sessions as it is now: its bytes, ``None`` when there is none, its own rows, and the file of the
    conversations found on disk beside it. All are read under the lock that every writer of the list holds, also while
    it makes the folder of a new session.

    The rows are the ones Qorqbot created: a found conversation has no work folder of this installation's making, so it
    is never one of the folders a complete backup must hold."""
    store = SessionStore(paths.expert_agents)
    if store.root.is_symlink() or not store.root.is_dir():
        return None, [], None
    try:
        with _list_locked(store.root):
            try:
                data = (store.root / INDEX_FILE).read_bytes()
            except FileNotFoundError:
                data = None
            try:
                found = (store.root / FOUND_FILE).read_bytes()
            except FileNotFoundError:
                found = None
            return data, store.own_rows(include_archived=True), found
    except BlockingIOError as error:
        raise _incomplete("expert_agents", "The part expert_agents holds a session index that is in use", _INDEX,
                          retryable=True) from error
    except (DomainError, OSError) as error:
        raise _incomplete("expert_agents", "The part expert_agents holds a session index that cannot be read",
                          _INDEX) from error


def _session_folder(row):
    return f"operations/expert-agents/{WORK_DIRECTORY}/{row['class']}/{row['id']}"


def _sessions(rows):
    """What must not be missing from the work folders, so that a complete backup hides no loss: ``(folders, files,
    above)``. ``folders`` must be real folders that can be read: ``work``, and the class folder and work folder of each
    session in ``rows``. ``files`` are Qorqbot's own in those, and ``above`` the folders on the way to them."""
    work = f"operations/expert-agents/{WORK_DIRECTORY}"
    folders, files, above = {work}, set(), set()
    for row in rows:
        session = _session_folder(row)
        folders |= {f"{work}/{row['class']}", session}
        for name in _OWN_FILES:
            files.add(f"{session}/{name}")
            above.update(f"{session}/{parent.as_posix()}" for parent in PurePosixPath(name).parents if parent.name)
    return folders, files, above


def _open_sessions(paths):
    """The runtime identities of the sessions whose host is there now. A folder that a host left behind is not one."""
    try:
        root = paths.instance_root / _HOSTS
        return {folder.name for folder in (root.iterdir() if root.is_dir() else ())
                if folder.is_dir() and not folder.is_symlink() and lock_held(folder / HOST_LOCK_FILE)}
    except OSError as error:
        raise _incomplete("expert_agents", "Which expert sessions are open cannot be read", _HOSTS) from error


def _open_unchanged(path, number):
    """``path`` opened to read while it is still the file with this file number, otherwise ``None``. A link is not
    followed and a pipe is not waited for."""
    try:
        descriptor = private_files.open_read(path.parent, path.name, nonblock=True)
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError as error:
        if error.errno in (errno.ELOOP, errno.ENXIO):  # a link or a socket now
            return None
        raise
    info = os.fstat(descriptor)
    if not stat.S_ISREG(info.st_mode) or info.st_ino != number:
        os.close(descriptor)
        return None
    return os.fdopen(descriptor, "rb")


class _Hashed:
    """A file read into an archive, which must get exactly ``size`` bytes: what a shorter file lacks is filled with
    zeros, for the caller to see by ``held`` and remove. ``error`` is a failed read of the file, not of the archive."""

    def __init__(self, content):
        self.content, self.sha256, self.held, self.error = content, hashlib.sha256(), 0, None

    def read(self, size):
        try:
            data = self.content.read(size)
        except OSError as error:
            self.error = error
            raise
        self.sha256.update(data)
        self.held += len(data)
        return data + bytes(size - len(data))


def _work_digest(path, number, size):
    """The digest of the first ``size`` bytes of a file in the work folders, ``None`` when another entry has taken its
    place. No more is read: a file that grows all the time has no end."""
    content = _open_unchanged(path, number)
    if content is None:
        return None
    with content:
        digest, left = hashlib.sha256(), size
        while left and (block := content.read(min(left, 1024 * 1024))):
            digest.update(block)
            left -= len(block)
    return digest.hexdigest()


class _NotWritten(Exception):
    """The backup could not be written: a fault of the destination, which is its cause, and not of the source."""


def _append(archive, stream, path, size, mode, content, digest):
    """Add a file of the work folders while it is read. It stays only when the bytes that were read have ``digest`` and the
    file still has ``size``; otherwise the archive is set back to where it was."""
    position, offset = stream.tell(), archive.offset
    info = tarfile.TarInfo(path)
    info.size, info.mode = size, mode
    reader = _Hashed(content)
    try:
        archive.addfile(info, reader)
        if reader.held == size and reader.sha256.hexdigest() == digest and os.fstat(content.fileno()).st_size == size:
            return True
        _set_back(archive, stream, position, offset)
        archive.members.pop()
        return False
    except OSError as error:
        if error is not reader.error:
            raise _NotWritten from error
        _set_back(archive, stream, position, offset)
        raise


def _add(archive, part, path, size, mode, source):
    """Add a file outside the work folders. A source that cannot be read, or has become shorter, has changed; a fault of
    the archive goes up as it is."""
    try:
        content = source.open("rb")
    except OSError as error:
        raise _changed(part, path) from error
    info = tarfile.TarInfo(path)
    info.size, info.mode = size, mode
    with content:
        reader = _Hashed(content)
        try:
            archive.addfile(info, reader)
        except OSError as error:
            if error is not reader.error:
                raise
            raise _changed(part, path) from error
    if reader.held != size:
        raise _changed(part, path)


def _set_back(archive, stream, position, offset):
    stream.seek(position)
    stream.truncate()
    archive.offset = offset


def _second_try(source, copy, room):
    """Copy a file that changed to ``copy`` and answer ``(size, mode, sha256)`` of what was copied; ``None`` when it
    changed again, is larger than ``room`` or is not a file any more. An ``OSError`` is one of reading the source."""
    try:
        before = source.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return None
    if not stat.S_ISREG(before.st_mode) or before.st_size > room:
        return None
    content = _open_unchanged(source, before.st_ino)
    if content is None:
        return None
    with content:
        reader, left = _Hashed(content), before.st_size
        try:
            with copy.open("wb") as output:
                private_files.set_private(copy)
                while left:
                    block = reader.read(min(left, 1024 * 1024))
                    output.write(block)
                    left -= len(block)
        except OSError as error:
            if error is reader.error:
                raise
            raise _NotWritten from error
    try:
        after = source.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return None
    same = (before.st_size, before.st_mtime_ns, before.st_ino) == (after.st_size, after.st_mtime_ns, after.st_ino)
    if not same or reader.held != before.st_size:
        return None
    return before.st_size, stat.S_IMODE(before.st_mode) & 0o777, reader.sha256.hexdigest()


def _gone_at(root, path):
    """The topmost folder below ``work`` on the way to ``path`` that is not there, or ``path`` itself."""
    names = path.split("/")
    return next((above for above in ("/".join(names[:depth]) for depth in range(4, len(names)))
                 if not os.path.lexists(root / above)), path)


def _look(paths, part, projects, sessions, *, hashes=True):
    """What one part holds, by path: ``None`` for a folder, ``(size, mtime_ns, file number, mode, sha256)`` for a file,
    ``("link", target)`` for a link and ``("not_saved", reason)`` for what cannot be saved.

    The last two exist only below ``expert-agents/work``, so that no agent can stop every backup. Elsewhere, and where
    ``sessions`` (``_sessions``) says so, a link, a special file or a refused permission refuses the backup.

    Below ``work`` and below the recorded conversations' archive what goes away during the look is left out, and without
    ``hashes`` no file there is read."""
    if part.name == "whatsapp_privacy":
        return {}
    found, longest = {}, _longest_path(paths.instance_root)
    folders, files, above = sessions

    def refuse(message, relative):
        raise _incomplete(part.name, f"The part {part.name} holds {message}", relative)

    def add(relative):
        """Note one entry and return the names in it, when it is a folder to enter."""
        name, in_work = relative.rsplit("/", 1)[-1], _in_work(relative) and relative not in folders
        # In the work folders every file is an agent's, also one with the name of a temporary file.
        if _skipped(relative, part) or not in_work and name.startswith(TEMPORARY_PREFIXES):
            return ()
        grows = in_work or _in_transcripts(relative)
        path, folder = paths.instance_root / relative, False
        if in_work and len(os.fsencode(path)) > longest:
            found[relative] = ("not_saved", "a path that is too long")  # the topmost one: nothing below it is entered
            return ()
        try:
            try:
                info = path.lstat()
            except FileNotFoundError:
                return ()
            except NotADirectoryError:
                if grows:
                    return ()
                raise
            folder, reason = stat.S_ISDIR(info.st_mode), _unnameable(name)
            if relative in folders and not folder:
                refuse("something that is not a folder where a session's work belongs", relative)
            if reason:
                if not in_work:
                    refuse(reason, relative)
                found[relative] = ("not_saved", reason)
            elif folder:
                names = sorted(os.listdir(path))
                os.lstat(os.path.join(path, "."))  # a folder that can be listed but not entered is named itself, once
                found[relative] = None
                return names
            elif stat.S_ISREG(info.st_mode):
                # A file that grows with the service is hashed up to the size that was looked at; everything else whole.
                digest = (_digest(path) if not grows else
                          _work_digest(path, info.st_ino, info.st_size) if hashes else None)
                found[relative] = (info.st_size, info.st_mtime_ns, info.st_ino, stat.S_IMODE(info.st_mode) & 0o777,
                                   digest)
            elif not in_work:
                refuse("a link or special file", relative)
            elif stat.S_ISLNK(info.st_mode):
                target = private_files.read_link(path)  # the text only: the target is never opened
                reason = _unnameable(target.replace("\\", "/"))
                # Where Qorqbot keeps its own files, a link is saved only when what it points to is saved as well.
                if relative in files | above and (reason or _leaves_its_session({"path": relative, "target": target})):
                    refuse("a link or special file", relative)
                found[relative] = ("not_saved", f"a link to {reason}") if reason else ("link", target)
            elif relative in files:
                refuse("a link or special file", relative)
            else:
                found[relative] = ("not_saved", "a socket" if stat.S_ISSOCK(info.st_mode)
                                   else "a pipe" if stat.S_ISFIFO(info.st_mode) else "a device")
        except OSError as error:
            # An expert at work removes and replaces its files and folders, and the recording does the same in its archive.
            if grows and isinstance(error, (FileNotFoundError, NotADirectoryError)):
                return ()
            # Only a refused permission is the agent's doing. Another fault may be a damaged disk and stops the backup.
            kind = "folder" if folder else "file"
            if isinstance(error, PermissionError) and in_work and relative not in files | above:
                found[relative] = ("not_saved", f"no permission to read the {kind}")
                return ()
            raise _incomplete(part.name, f"The part {part.name} holds a {kind} that cannot be read", relative) from error
        return ()

    for place in part.places:
        for project in projects if "{project}" in place else ("",):
            start = place.replace("{project}", project)
            # A link on the way to a place would lead the copy somewhere else.
            for parent in Path(start).parents:
                if (paths.instance_root / parent).is_symlink():
                    refuse("a link or special file", parent.as_posix())
            # A list, not recursion: a tree can be deeper than Python's stack.
            pending = [start]
            while pending:
                relative = pending.pop()
                pending += (f"{relative}/{name}" for name in reversed(add(relative)))
    if part.name == "expert_agents":
        for session in folders:
            # ``work/<class>/<session>`` of the index. The product never removes one, so what was in it is gone.
            if session.count("/") == 4 and session not in found:
                found[session] = ("not_saved", "the work folder is not there")
    return found


def empty_tree(folder):
    """Remove all that ``folder`` holds, without recursion and without following a link. ``shutil.rmtree`` fails on a
    tree about 1,000 levels deep, which the work of a session can be."""
    for parent, folders, names in os.walk(folder, topdown=False):
        for name in names:
            os.unlink(os.path.join(parent, name))
        for name in folders:
            path = os.path.join(parent, name)
            (os.unlink if os.path.islink(path) else os.rmdir)(path)


def _data_version(connection):
    return connection.execute("PRAGMA data_version").fetchone()[0]


def _copy_store(connection, target):
    os.close(private_files.create_file(target.parent, target.name))
    with closing(sqlite3.connect(target)) as copy:
        connection.backup(copy)


def _chats(held):
    """The number of chats of a version 1 privacy file, or ``None`` when the bytes are not one."""
    try:
        value = json.loads(held)
    except (ValueError, RecursionError):
        return None
    if not (isinstance(value, dict) and set(value) == {"version", "chats"} and type(value["version"]) is int
            and value["version"] == 1 and isinstance(value["chats"], list)):
        return None
    good = all(isinstance(rule, dict) and set(rule) == {"chat_id", "aliases", "mode", "name"}
               and isinstance(rule["chat_id"], str) and rule["chat_id"] and isinstance(rule["aliases"], list)
               and all(isinstance(alias, str) and alias for alias in rule["aliases"])
               and rule["mode"] in ("hidden", "send_only") and isinstance(rule["name"], str) for rule in value["chats"])
    return len(value["chats"]) if good else None


def _privacy(root):
    """``(bytes, chats, reason)`` of the WhatsApp chat privacy choices, read once and whole, without following a link.
    ``reason`` says why a file that is there cannot be saved; all are empty when there is none. Neither a name nor an
    id of a chat leaves this function."""
    def unsaved(why):
        return None, 0, f"It {why}, so it could not be saved."

    path = root / PRIVACY
    if any((root / parent).is_symlink() for parent in list(Path(PRIVACY).parents)[:-1]):
        return unsaved("is a link")
    try:
        info = private_files.stat_entry(path.parent, path.name)
        if stat.S_ISLNK(info.st_mode):
            return unsaved("is a link")
        if info.st_size > _PRIVACY_LIMIT:
            return unsaved("is too large")
        if not private_files.is_private(info):
            return unsaved("is not private")
        held = private_files.read_private_file(path, max_bytes=_PRIVACY_LIMIT)
    except (FileNotFoundError, NotADirectoryError):
        return None, 0, None
    except (PermissionError, PrivateFileError):
        return unsaved("cannot be read")
    except OSError as error:
        raise _incomplete("whatsapp_privacy", "The WhatsApp chat privacy choices cannot be read", PRIVACY) from error
    chats = _chats(held)
    return unsaved("is damaged") if chats is None else (held, chats, None)


def choices_lost(not_saved):
    """Whether the WhatsApp chat privacy choices were there and were not saved."""
    return any(entry["path"] == PRIVACY for entry in not_saved)


def closed_file(root):
    """Where a restored ``root`` holds the privacy file."""
    return root / _below(PRIVACY)


def keep_closed(root, not_saved):
    """When the privacy choices were there and were not saved, put a file that no reader accepts at their place below the
    restored ``root``: WhatsApp stays off, and no restore takes them for "no rules"."""
    if choices_lost(not_saved):
        path = closed_file(root)
        private_files.make_private_folders(path.parent)
        with os.fdopen(private_files.create_file(path.parent, path.name), "wb") as output:
            output.write(_CLOSED)


def closed_notice(path):
    """What a restore says at its end about the file that ``keep_closed`` made, which now lies at ``path``."""
    return ("Your WhatsApp chat privacy choices were damaged when the backup was made. WhatsApp stays off until you "
            f"move the file {path} away. After that every chat is visible to the agent until "
            "you hide it again.")


def require_needed(paths):
    """Refuse an installation that lacks a place a start needs."""
    for part in SAVED:
        needed = list(part.needed)
        # An installation with a receipt is started with a command that names its extension selection.
        if part.name == "settings" and (paths.instance_root / "config/initialization-receipt.json").is_file():
            needed.append("config/extensions.json")
        for place in needed:
            if not (paths.instance_root / place).exists():
                raise _incomplete(part.name, f"The part {part.name} is missing", place)


def capture(paths, database, destination, projects, check, *, full=False):
    """Copy every saved part into ``destination``. ``projects`` are the registered folders below the installation.

    The Agentic module's shared authoring lock and the history lock are held until the second look, and each store's
    ``data_version`` is read before the first look and after the second on one connection.

    Expert sessions may work all along. The list of sessions is read once and saved as read, and their conversations are
    recorded as the backup runs. In the work folders and in that archive a file that changes while it is copied is tried
    once more, and what changes, appears or goes away there does not stop the backup: it is saved whole or named in
    ``not_saved``."""
    with (Store(paths.agentic_runtime).lock(exclusive=False, timeout=10), history_for(database, paths).locked(),
          ExitStack() as opened):
        watched = {}
        for part in SAVED:
            for store in part.stores:
                source = paths.instance_root / store
                if source.is_file() and not source.is_symlink():
                    try:
                        connection = opened.enter_context(closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)))
                        watched[store] = connection, _data_version(connection)
                    except sqlite3.Error as error:
                        raise _incomplete(part.name, f"The part {part.name} holds a store that cannot be read",
                                          store) from error
        open_sessions = _open_sessions(paths)
        index, rows, found = _index(paths)
        sessions = _sessions(rows)
        looks = {part.name: _look(paths, part, projects, sessions) for part in SAVED}
        # A session opened since the list was read has a folder and no entry in the list that is saved.
        _, rows_now, _found_now = _index(paths)
        known = {row["id"] for row in rows}
        opened_since = [_session_folder(row) for row in rows_now if row["id"] not in known]

        def of_a_new_session(path):
            return any(path == folder or path.startswith(folder + "/") for folder in opened_since)

        looks["expert_agents"] = {path: look for path, look in looks["expert_agents"].items()
                                  if not of_a_new_session(path)}
        destination.mkdir(mode=0o700)
        (destination / _STORES).mkdir(mode=0o700)
        files, folders, links, not_saved, again = [], [], [], {}, []

        def leave_out(path, reason):
            # A path that is too long to open is too long to repeat in full.
            named = shown(path)[:200] if reason == "a path that is too long" else shown(path)
            not_saved[path] = {"path": named, "reason": reason, "kind": "special" if reason in _SPECIAL else "file"}

        for folder in opened_since:
            leave_out(folder, _CHANGED)

        privacy, hidden, reason = _privacy(paths.instance_root)
        if reason:
            leave_out(PRIVACY, reason)

        def unreadable(path, error):
            """A file of the work folders that cannot be opened or read while it is copied."""
            if isinstance(error, PermissionError) and path not in sessions[1]:
                leave_out(path, "no permission to read the file")
            else:
                raise _incomplete("expert_agents", "The part expert_agents holds a file that cannot be read",
                                  path) from error

        with (destination / _ARCHIVE).open("xb") as stream:
            private_files.set_private(stream.name)
            with tarfile.open(fileobj=stream, mode="w:", format=tarfile.PAX_FORMAT) as archive:
                for part in SAVED:
                    for path, look in looks[part.name].items():
                        check()
                        if path in (_INDEX, _FOUND):
                            continue  # what was read is saved below, whatever the file holds now
                        if look is None:
                            folders.append({"part": part.name, "path": path, **_rights(paths.instance_root / path)})
                            continue
                        if look[0] == "not_saved":
                            leave_out(path, look[1])
                            continue
                        if look[0] == "link":
                            info = tarfile.TarInfo(path)
                            info.type, info.linkname = tarfile.SYMTYPE, look[1]
                            archive.addfile(info)
                            links.append({"part": part.name, "path": path, "target": look[1]})
                            continue
                        size, _, number, mode, digest = look
                        item = {"part": part.name, "path": path, "size": size, "mode": mode, "sha256": digest}
                        source = paths.instance_root / path
                        if path in part.stores:
                            copy = destination / _STORES / (part.name + ".sqlite3")
                            try:
                                _copy_store(watched[path][0], copy)
                            except (KeyError, sqlite3.Error) as error:
                                raise _incomplete(part.name, f"The part {part.name} holds a store that cannot be copied",
                                                  path) from error
                            item.update(store=True, size=copy.stat().st_size, sha256=_digest(copy))
                        elif _in_work(path) or _in_transcripts(path):
                            try:
                                content = _open_unchanged(source, number) if digest else None
                                with content or nullcontext():
                                    whole = content and _append(archive, stream, path, size, mode, content, digest)
                            except _NotWritten as error:
                                raise error.__cause__
                            except OSError as error:
                                unreadable(path, error)
                                continue
                            if not whole:
                                again.append(path)
                                continue
                        else:
                            _add(archive, part.name, path, size, mode, source)
                        files.append(item)
                for path, content in ((_INDEX, index), (_FOUND, found)):
                    if content is None:
                        continue
                    info = tarfile.TarInfo(path)
                    info.size, info.mode = len(content), 0o600
                    archive.addfile(info, io.BytesIO(content))
                    files.append({"part": "expert_agents", "path": path, "size": len(content), "mode": 0o600,
                                  "sha256": hashlib.sha256(content).hexdigest()})
                if privacy is not None:
                    info = tarfile.TarInfo(PRIVACY)
                    info.size, info.mode = len(privacy), 0o600
                    archive.addfile(info, io.BytesIO(privacy))
                    files.append({"part": "whatsapp_privacy", "path": PRIVACY, "size": len(privacy), "mode": 0o600,
                                  "sha256": hashlib.sha256(privacy).hexdigest()})
                tries, room, copy = AGAIN_FILES, AGAIN_BYTES, destination / "again"
                for path in again:
                    check()
                    source, own, result = paths.instance_root / path, path in sessions[1], None
                    try:
                        # Qorqbot's own files are few and small: they are tried also when the limit is used up.
                        if own or tries:
                            result = _second_try(source, copy, float("inf") if own else room)
                        if result is None and own and os.path.isdir(paths.instance_root / "/".join(path.split("/")[:5])) \
                                and not _regular(source):
                            raise _incomplete("expert_agents", "The part expert_agents lost a file of Qorqbot's own", path)
                    except _NotWritten as error:
                        raise error.__cause__
                    except OSError as error:
                        unreadable(path, error)
                        continue
                    if not own:
                        tries = max(tries - 1, 0)
                    if result is None:
                        leave_out(_gone_at(paths.instance_root, path), _CHANGED)
                        continue
                    size, mode, digest = result
                    if not own:
                        room -= size
                    info = tarfile.TarInfo(path)
                    info.size, info.mode = size, mode
                    with copy.open("rb") as content:
                        archive.addfile(info, content)
                    files.append({"part": "expert_agents", "path": path, "size": size, "mode": mode, "sha256": digest})
                copy.unlink(missing_ok=True)
            stream.flush()
            os.fsync(stream.fileno())
        for part in SAVED:
            now = _look(paths, part, projects, sessions, hashes=False)
            before = looks[part.name]
            if (_outside_work(now) != _outside_work(before)
                    or any(store in watched and _data_version(watched[store][0]) != watched[store][1]
                           for store in part.stores)
                    or part.name == "whatsapp_privacy" and _privacy(paths.instance_root) != (privacy, hidden, reason)):
                raise _changed(part.name)
            appeared = None
            # Sorted by name after name, what lies below a folder follows it at once: the folder alone is named.
            for path in sorted((path for path in now.keys() - before.keys()
                                if _in_work(path) or _in_transcripts(path)),
                               key=lambda path: path.split("/")):
                if of_a_new_session(path) or appeared and path.startswith(appeared + "/"):
                    continue
                appeared, look = path, now[path]
                leave_out(path, look[1] if look and look[0] == "not_saved" else _CHANGED)
        open_sessions |= _open_sessions(paths)
    manifest = SourceManifest({"schema_version": 1, "importer_version": "1", "source_root": str(paths.instance_root),
                               "projects": [], "files": files, "folders": folders, "links": links,
                               "archive_sha256": _digest(destination / _ARCHIVE)})
    atomic_write(destination / _MANIFEST, canonical_bytes(manifest.data) + b"\n")
    _fsync_directory(destination)
    contents = {}
    for part in SAVED:
        saved = [item for item in files if item["part"] == part.name]
        contents[part.name] = ({"state": "saved", "files": len(saved), "bytes": sum(item["size"] for item in saved)}
                               if saved or any(item["part"] == part.name for item in links) else {"state": "not_used"})
        contents[part.name]["name"] = part.owner
    if reason:
        contents["whatsapp_privacy"] = {"state": "not_saved", "name": owner_name("whatsapp_privacy")}
    elif not hidden:
        contents["whatsapp_privacy"] = {"state": "none", "note": _NO_CHAT, "name": owner_name("whatsapp_privacy")}
    contents["expert_agents"]["links_outside"] = sum(map(_leaves_its_session, links))
    working = {}
    for row in (*rows, *rows_now):
        if row["uuid"] in open_sessions:
            folder = _session_folder(row)
            working[folder] = {"name": row["name"] or _NO_NAME, "folder": folder,
                               "not_saved": sum(path == folder or path.startswith(folder + "/") for path in not_saved)}
    return {"installation": _digest(destination / _MANIFEST), "contents": contents,
            "left_out": left_out(full=full, privacy=contents["whatsapp_privacy"]["state"] == "saved"),
            "not_recognised": survey(paths),
            "not_saved": sorted(not_saved.values(), key=lambda item: item["path"]),
            "working": [working[folder] for folder in sorted(working)]}


def _rights(folder):
    """The rights to record of a folder; none for one that is gone, which a restore then keeps private."""
    try:
        return {"mode": private_files.mode_of(folder.lstat())}
    except (FileNotFoundError, NotADirectoryError):
        return {}


def _below(path):
    """Where what is at ``path`` below the installation folder lies below a restored root."""
    parts = PurePosixPath(path).parts
    return PurePosixPath(*parts[1:]) if parts[0] == "operations" else PurePosixPath("installation-parts", *parts)


def _outside_work(look):
    """What of a look must not differ between the two looks: the places no agent and no recording writes."""
    return {path: held for path, held in look.items()
            if not _in_work(path) and not _in_transcripts(path) and path not in (_INDEX, _FOUND)}


def _leaves_its_session(link):
    """Whether the link's target, by its text alone, lies outside the work folder of its session. A link above the
    session folders has none, so it counts as outside."""
    names = link["path"].split("/")
    if len(names) <= 5:
        return True
    folder = "/".join(names[:5])
    target = posixpath.normpath(posixpath.join(posixpath.dirname(link["path"]), link["target"]))
    return posixpath.isabs(link["target"]) or not (target == folder or target.startswith(folder + "/"))


def _damaged(part, path=None):
    message, details = f"The backup's part {part} is missing, cut off or changed", {"part": part}
    if path is not None:
        details["path"] = shown(path)
        message = f"{message}: {details['path']}"
    return DomainError("invalid_backup", message, details=details)


def _unrestorable(path, reason):
    path = shown(str(path))
    return DomainError("invalid_backup", f"The backup holds what cannot be restored, {reason}: {path}",
                       details={"part": FOLDER, "path": path})


def _covers(part, path):
    """Whether ``path`` lies in one of the places of ``part``."""
    names = path.split("/")
    for place in part.places:
        if "{project}" in place:
            below = place.split("/")[1:]
            if names[:2] == ["operations", "projects"] and any(
                    names[start:start + len(below)] == below for start in range(3, len(names))):
                return True
        elif _match("/".join(names[:place.count("/") + 1]), place):
            return True
    return False


def _check_manifest(manifest):
    """Refuse a manifest that would put something anywhere but where a saved part belongs."""
    parts, kinds = {part.name: part for part in SAVED}, {}
    for kind in ("files", "folders", "links"):
        for item in manifest[kind]:
            path = item["path"]
            try:
                _relative(path)  # relative, no ``..``, no empty or ``.`` name
            except AuthorityError as error:
                raise _unrestorable(path, "a path that is not allowed") from error
            part = parts.get(item["part"])
            retired = item["part"] == "settings" and path in _RETIRED_SETTINGS
            if part is None or not (_covers(part, path) or retired) or item.get("store") and path not in part.stores:
                raise _unrestorable(path, "a path that no saved part has")
            if path in kinds:
                raise _unrestorable(path, "a path that is there twice")
            if kind == "folders" and "mode" in item and not (type(item["mode"]) is int and 0 <= item["mode"] <= 0o777):
                raise _damaged(item["part"])
            if kind == "links" and not (_in_work(path) and item["target"] and "\0" not in item["target"]):
                raise _unrestorable(path, "a link outside the work of expert sessions")
            kinds[path] = kind
    # Sorted by name after name, what lies below a path follows it at once.
    leaf = None
    for key, path in sorted((path.replace("/", "\0"), path) for path in kinds):
        if leaf and key.startswith(leaf):
            raise _unrestorable(path, "a path below a file or a link")
        if kinds[path] != "folders":
            leaf = key + "\0"


def _members(archive):
    """``(name, what it holds)`` of each member: a file's digest or a link's target. Another kind holds ``None``."""
    with tarfile.open(archive, "r:") as source:
        for member in source:
            if member.issym():
                yield member.name, ("link", member.linkname)
            elif member.isfile():
                content, digest = source.extractfile(member), hashlib.sha256()
                for block in iter(lambda: content.read(1024 * 1024), b""):
                    digest.update(block)
                yield member.name, digest.hexdigest()
            else:
                yield member.name, None


def _regular(path):
    """Whether ``path`` is there as a file, without following a link. A failed look raises."""
    try:
        return stat.S_ISREG(path.lstat().st_mode)
    except (FileNotFoundError, NotADirectoryError):
        return False


def _check_archive(archive, manifest, changed):
    """Compare the archive with the manifest and raise for the first difference.

    A link is named by its path. ``changed`` says that the archive's bytes are not the ones that were written."""
    expected = {item["path"]: (item["part"], item["sha256"]) for item in manifest["files"] if not item.get("store")}
    links = {item["path"]: (item["part"], ("link", item["target"])) for item in manifest["links"]}
    expected.update(links)
    held, extra = {}, []
    try:
        for name, holds in _members(archive):
            if name not in expected or name in held or holds is None:
                extra.append(name)
            held[name] = holds
    except tarfile.TarError:
        if not changed:
            raise
    for path, (part, holds) in links.items():
        if held.get(path) != holds:
            raise _damaged(part, path)
    order = [part.name for part in SAVED]
    for path, (part, holds) in sorted(expected.items(), key=lambda entry: order.index(entry[1][0])):
        if held.get(path) != holds:
            raise _damaged(part)
    if extra:
        raise _unrestorable(extra[0], "an archive member that the manifest does not name")
    if changed:
        raise _damaged(FOLDER)


def verify(directory, expected, copy_for_check):
    """Read every byte of ``directory`` against its manifest, check what it would put where, and return the manifest.

    Only bytes that differ from the manifest, or a file that is not there, are reported as damage of the backup. A failed
    read raises what it is. ``copy_for_check(path, sha256, folder)`` gives a private copy of a store to open."""
    if directory.is_symlink() or not _regular(directory / _MANIFEST) or _digest(directory / _MANIFEST) != expected:
        raise _damaged(FOLDER)
    data = json.loads((directory / _MANIFEST).read_text(encoding="utf-8"))
    _check_manifest(data)  # before the shared manifest check, which does not name the path it refuses
    manifest = SourceManifest(data).to_dict()
    archive = directory / _ARCHIVE
    if not _regular(archive):
        first = next((part.name for part in SAVED for item in manifest["files"]
                      if item["part"] == part.name and not item.get("store")), FOLDER)
        raise _damaged(first)
    _check_archive(archive, manifest, _digest(archive) != manifest["archive_sha256"])
    for item in manifest["files"]:
        if not item.get("store"):
            continue
        store = directory / _STORES / (item["part"] + ".sqlite3")
        if store.parent.is_symlink() or not _regular(store) or _digest(store) != item["sha256"]:
            raise _damaged(item["part"])
        with private_files.temporary_folder(prefix="qorqut-backup-verify-") as folder:
            copy = copy_for_check(store, item["sha256"], Path(folder))
            try:
                with closing(sqlite3.connect(copy)) as connection:
                    sound = connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            except sqlite3.Error as error:
                sound, cause = False, error
            else:
                cause = None
            if not sound:
                # The bytes are the ones the manifest names, so this is no proof of later damage.
                raise DomainError("storage_error", f"The store of the part {item['part']} fails its check",
                                  details={"part": item["part"]}) from cause
    return manifest


def place(directory, manifest, destination):
    """Put a verified component into a rehearsal: the parts below ``operations/`` in place, the others into
    ``installation-parts/``.

    Every folder is made private. Returns ``{path below destination: mode}`` of the recorded folders, which the caller
    sets when nothing more is written into them."""
    def target(path):
        return destination / _below(path)

    def put(item, content):
        path = target(item["path"])
        if path.exists():
            # A registered file is already there from the authored component.
            if _digest(path) != item["sha256"]:
                raise DomainError("invalid_restore", "A restored file differs between two components of the backup",
                                  details={"part": item["part"]})
            return
        private_files.make_private_folders(path.parent)
        with os.fdopen(private_files.create_file(path.parent, path.name), "wb") as output:
            shutil.copyfileobj(content, output)
            output.flush()
            os.fsync(output.fileno())
        private_files.set_private(path, mode=item["mode"])

    # A folder before what it holds: making the missing folders above a deep one in one call would recurse.
    for item in sorted(manifest["folders"], key=lambda item: item["path"]):
        private_files.make_private_folders(target(item["path"]))
    by_name = {item["path"]: item for item in manifest["files"]}
    with tarfile.open(directory / _ARCHIVE, "r:") as archive:
        for member in archive:
            if member.isfile():
                put(by_name[member.name], archive.extractfile(member))
    for item in manifest["files"]:
        if item.get("store"):
            with (directory / _STORES / (item["part"] + ".sqlite3")).open("rb") as content:
                put(item, content)
    for item in manifest["files"]:
        if _digest(target(item["path"])) != item["sha256"]:
            raise DomainError("invalid_restore", "A restored file does not match the backup", details={"part": item["part"]})
    # Links come last, after every file, folder and digest, so that nothing is ever written through one.
    for item in manifest["links"]:
        path = target(item["path"])
        private_files.make_private_folders(path.parent)
        try:
            private_files.make_link(item["target"], path)
        except FileExistsError as error:
            raise DomainError("invalid_restore", f"Something is already where a link belongs: {shown(item['path'])}",
                              details={"part": item["part"], "path": shown(item["path"])}) from error
    # Locks are not saved, and the Agentic module does not open a state without its lock file.
    os.close(private_files.create_file(destination / ".runtime" / "agentic", LOCK_NAME))
    # The restored root itself stays private.
    return {_below(item["path"]).as_posix(): item["mode"] for item in manifest["folders"]
            if "mode" in item and _below(item["path"]).parts}


def described(metadata):
    """A generation's metadata as a result: whether it is complete, and by name what it holds and what it does not."""
    if metadata["schema_version"] == 3:
        return {**metadata, "complete": True}
    return {**metadata, "complete": False, "contents": {part.name: {"state": "missing", "name": part.owner}
                                                        for part in SAVED},
            "left_out": left_out(), "not_recognised": [], "not_saved": [], "working": []}
