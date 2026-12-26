import errno
import hashlib
from itertools import accumulate
import os
import re
import stat
import time

from qorqut_system import private_files

REGULAR, EXECUTABLE = "100644", "100755"
CHUNK = 1 << 20
SNIFF = 8192
MAX_DEPTH = 64
# A file that changed less than this before it was read is read again next time: a second change within the same clock
# tick would leave its times as they were.
SETTLE_NS = 2_000_000_000

EXCLUDED_NAMES = {name: reason for reason, names in {
    "nested_git": (".git",),
    "runtime": (".runtime",),
    "provider_config": (".claude", ".codex", ".gemini", ".mcp.json", ".claude.json"),
    "cache": ("__pycache__", ".cache", "cache", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".tox", ".npm",
              ".pnpm-store"),
    "virtualenv": (".venv", "venv"),
    "node_modules": ("node_modules",),
    "credentials": ("credentials", ".credentials", ".netrc", "_netrc", ".npmrc", ".pypirc", ".git-credentials",
                    ".htpasswd", ".ssh", ".aws", ".gnupg", ".azure", ".kube"),
}.items() for name in names}
# The group that matches is the reason. Git itself drops the unsafe names from an index without a word.
EXCLUDED_PATTERN = re.compile(r"""
    (?P<unsafe_name> \.git[ .]* | git~\d+ )
  | (?P<env_file> \.env (?:\..*)? )
  | (?P<credentials> (?: \.?credentials\. | client_secret | service[-_]account ) .* )
  | (?P<private_key> .* \. (?:pem|key|p8|p12|pfx|jks|keystore|ppk) | id_(?:rsa|dsa|ecdsa|ed25519) (?:\..*(?<!\.pub))? )
""", re.VERBOSE | re.DOTALL)
PRIVATE_KEY = re.compile(rb"^-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----|^PuTTY-User-Key-File-", re.MULTILINE)


class _Excluded(Exception):
    """The path does not belong to history."""


class _Incomplete(Exception):
    """The path could not be captured this time, so its saved version stays."""


CHANGED = "changed_during_capture"


def excluded_name(name):
    name = name.lower()
    match = EXCLUDED_PATTERN.fullmatch(name)
    return EXCLUDED_NAMES.get(name) or match and match.lastgroup


def blob_hash(size, data=b""):
    """The SHA-1 that names a Git blob of ``size`` bytes; feed it the ``data`` that is not given here."""
    return hashlib.sha1(b"blob %d\0" % size + data)


def _mode(info):
    return EXECUTABLE if private_files.mode_of(info, mask=0o100) else REGULAR


def _identity(info):
    return [info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_ino, info.st_dev]


def _joined(parts):
    """``a``, ``a/b``, ``a/b/c``"""
    return accumulate(parts, "{}/{}".format)


def _access(operation, *arguments, **options):
    try:
        return operation(*arguments, **options)
    except FileNotFoundError:
        raise _Incomplete(CHANGED) from None
    except OSError as error:
        raise _Excluded("symlink") if error.errno == errno.ELOOP else _Incomplete("unreadable") from None


def _open_folder(parent, name):
    try:
        return private_files.open_child_folder(parent, name)
    except FileNotFoundError:
        raise
    except OSError:
        try:
            mode = private_files.stat_entry(parent, name).st_mode
        except OSError:
            raise _Incomplete(CHANGED) from None
        if stat.S_ISDIR(mode):
            raise _Incomplete("unreadable") from None
        raise _Excluded("symlink" if stat.S_ISLNK(mode) else "not_a_directory") from None


def _bare_repository(folder, names):
    try:
        return {"head", "objects", "refs"} <= names and all(
            stat.S_ISDIR(private_files.stat_entry(folder, name).st_mode) for name in ("objects", "refs"))
    except OSError:
        return False


def _require_same(parent, name, file, before):
    """The open file did not change since ``before``, and its name still leads to it."""
    same = _identity(private_files.stat_folder(file)) == _identity(before)
    try:
        now = private_files.stat_entry(parent, name)
    except OSError:
        same = False
    if not same or not stat.S_ISREG(now.st_mode) or not os.path.samestat(now, before):
        raise _Incomplete(CHANGED)


def _inspect(parent, name, file):
    """The stat, the blob ID and whether the file had settled when it was read."""
    before, started = private_files.stat_folder(file), time.time_ns()
    if not stat.S_ISREG(before.st_mode):
        raise _Excluded("special_file")
    digest, head, left = blob_hash(before.st_size), b"", before.st_size
    while left >= 0 and (chunk := os.read(file, CHUNK)):
        head = head or chunk[:SNIFF]
        digest.update(chunk)
        left -= len(chunk)
    if left:
        raise _Incomplete(CHANGED)
    _require_same(parent, name, file, before)
    if PRIVATE_KEY.search(head):
        raise _Excluded("private_key")
    return before, digest.hexdigest(), max(before.st_mtime_ns, before.st_ctime_ns) <= started - SETTLE_NS


class Capture:
    """Collects ``entries`` (``{path: (mode, blob ID)}``) of authored files and writes their new blobs through ``git``.
    ``base`` holds the entries of the last snapshot, ``cache`` its ``fresh``: files known by their stat alone."""

    def __init__(self, git, base, cache, *, excluded=frozenset()):
        self.git, self.base, self.cache, self.excluded = git, base, cache, frozenset(excluded)
        self.entries, self.fresh = {}, {}
        self.areas, self.exclusions, self.incomplete = [], [], []
        self.carry = set()
        self.files = self.bytes = 0

    def exclude_area(self, label, reason):
        self.exclusions.append((label, reason))

    def scan_area(self, root, parts):
        """``parts`` lead from the open folder ``root`` to the area, which may be missing."""
        self.areas.append("/".join(parts))
        folder, path = private_files.duplicate_folder(root), ""
        try:
            for part, path in zip(parts, _joined(parts)):
                try:
                    child = _open_folder(folder, part)
                except FileNotFoundError:
                    return
                folder.close()
                folder = child
            self._walk(folder, path, 0)
        except (_Excluded, _Incomplete) as skip:
            self._skip(path, skip)
        finally:
            folder.close()

    def finish(self):
        """The entries, with the saved version of every path that could not be captured now."""
        for path, entry in self.base.items():
            if path not in self.entries and not self.carry.isdisjoint(_joined(path.split("/"))) and self._allowed(path):
                self.entries[path] = entry
        return self.entries

    def _allowed(self, path):
        for area in self.areas:
            if path.startswith(area + "/"):
                inside = path[len(area) + 1:].split("/")
                return not any(map(excluded_name, inside)) and self.excluded.isdisjoint(
                    f"{area}/{below}" for below in _joined(inside))
        return False

    def _skip(self, path, skip):
        if isinstance(skip, _Excluded):
            self.exclusions.append((path, str(skip)))
        else:
            self.incomplete.append((path, str(skip)))
            self.carry.add(path)

    def _walk(self, folder, path, depth):
        if depth > MAX_DEPTH:
            raise _Incomplete("depth_limit")
        try:
            names = sorted(private_files.list_entries(folder), key=os.fsencode)
        except OSError:
            raise _Incomplete("unreadable") from None
        lowered = {name.lower() for name in names}
        if ".git" in lowered or _bare_repository(folder, lowered):
            raise _Excluded("nested_git")
        if "pyvenv.cfg" in lowered:
            raise _Excluded("virtualenv")
        for name in names:
            child = f"{path}/{name}"
            try:
                self._entry(folder, name, child, depth)
            except (_Excluded, _Incomplete) as skip:
                self._skip(child, skip)

    def _entry(self, parent, name, path, depth):
        reason = excluded_name(name) or path in self.excluded and "generated_projection"
        if reason:
            raise _Excluded(reason)
        info = _access(private_files.stat_entry, parent, name)
        if stat.S_ISDIR(info.st_mode):
            try:
                folder = _open_folder(parent, name)
            except FileNotFoundError:
                raise _Incomplete(CHANGED) from None
            try:
                self._walk(folder, path, depth + 1)
            finally:
                folder.close()
        elif stat.S_ISREG(info.st_mode):
            self._file(parent, name, path, info)
        else:
            raise _Excluded("symlink" if stat.S_ISLNK(info.st_mode) else "special_file")

    def _file(self, parent, name, path, info):
        saved, settled = self.base.get(path), True
        entry = saved
        if not saved or saved[0] != _mode(info) or self.cache.get(path) != [*_identity(info), *saved]:
            file = _access(private_files.open_read, parent, name, nonblock=True)
            try:
                info, oid, settled = _access(_inspect, parent, name, file)
                entry = _mode(info), oid
                if entry != saved:
                    os.lseek(file, 0, os.SEEK_SET)
                    with os.fdopen(file, "rb", buffering=0, closefd=False) as stream:
                        stored = self.git.write_blob(stdin=stream)
                    _require_same(parent, name, file, info)
                    if stored != oid:
                        raise _Incomplete(CHANGED)
            finally:
                os.close(file)
        self.entries[path] = entry
        self.files += 1
        self.bytes += info.st_size
        if settled:
            self.fresh[path] = [*_identity(info), *entry]
