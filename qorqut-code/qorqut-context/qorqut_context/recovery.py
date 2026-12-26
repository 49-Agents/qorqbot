from __future__ import annotations

from collections.abc import Mapping
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
import hashlib
from itertools import combinations
import json
import os
from pathlib import Path
import re
import shutil
import stat

from qorqut_system import locks, private_files

from . import controlled, questions
from .engine import Context, atomic_write, check_ownership, file_lock
from .git_store import FORMAT_VERSION, PUBLIC_REF, READABLE_VERSIONS, Git, Snapshot
from .schema import FULL_HASH, Conflict, ContextError, digest, encode, matches, sha256

FORMAT = "qorqut-context-recovery"
VERSION = 1
COMPONENT = "qorqut-context"
RESTORE_FORMAT = "qorqut-context-restore"
MANIFEST = "manifest.json"
PACK = "git/objects.pack"
LOG_ROOT = "git/logs"
RUNTIME_ROOT = "runtime"
MARKERS = {"repository": ".git/qorqut-context/runtime.json", "runtime": "context.json"}
PHASES = ("started", "staged", "bound", "runtime_installed", "repository_installed", "complete")
# The members of the engine's records whose object must exist. Other values that look like one count if they resolve.
_REQUIRED = {"base_revision", "published_commit", "expected_revision", "expected_previous_commit", "commit"}
_CONFIG = {"core." + name for name in ("repositoryformatversion", "filemode", "bare", "logallrefupdates", "ignorecase",
                                       "precomposeunicode", "symlinks")}
_EVENT, _ATTEMPT = "[a-z0-9]{5}", "[0-9a-f]{32}"

# What each path is, by the first pattern that matches all of it. Anything else fails the capture instead of being dropped.
_GIT_FOLDERS = (("dir", "(objects|refs|logs|hooks|info|branches|qorqut-context)(/.*)?"),)
_GIT_FILES = (
    ("lock", r"qorqut-context/(writer|propagation)\.lock"),
    ("busy", r".*\.lock|objects/[0-9a-f]{2}/tmp_obj_[^/]*|objects/pack/tmp_[^/]*"),
    ("head", "HEAD"), ("config", "config"), ("ref", "packed-refs|refs(/.*)?"), ("log", "logs(/.*)?"),
    ("marker", r"qorqut-context/runtime\.json"),
    ("object", r"objects/[0-9a-f]{2}/([0-9a-f]{38}|[0-9a-f]{62})|objects/pack/pack-[0-9a-f]+\.(pack|idx)"),
    ("forbidden", r"objects/info/(http-)?alternates|objects/pack/[^/]*\.(keep|promisor|mtimes)"),
    ("derived", r"description|index|info/exclude|hooks/[^/]*\.sample|objects/pack/([^/]*\.(rev|bitmap)|multi-pack-index)"
                r"|objects/info/(packs|commit-graph|commit-graphs/.*)"))
_RUNTIME_FOLDERS = (("dir", f"events(/{_EVENT})?|questions|runs(/{_EVENT}(/{_ATTEMPT}(/.*)?)?)?"),)
_RUNTIME_FILES = (
    ("marker", r"context\.json"), ("lock", r"writer\.lock"), ("transient", r"(.*/)?\.write-[^/]*|git-index-[^/]*"),
    ("authority", rf"pending\.json|events/{_EVENT}/input\.bin|questions/{_EVENT}\.json|runs/{_EVENT}/{_ATTEMPT}/.*"),
    ("derived", r"search-[^/]+\.sqlite3(-journal|-wal|-shm)?"))


class RecoveryError(ContextError):
    def __init__(self, code, message, *, retryable=False, details=None):
        super().__init__(message)
        self.code, self.retryable, self.details = code, retryable, details or {}


def _require(condition, code, message, **options):
    if not condition:
        raise RecoveryError(code, message, **options)


@contextmanager
def _failing(caught, code, message, **options):
    """Turn a ``caught`` error into a refusal. Its text completes a ``message`` that is empty or ends with a colon."""
    try:
        yield
    except RecoveryError:
        raise
    except caught as error:
        raise RecoveryError(code, f"{message}{error}" if message[-2:] in ("", ": ") else message, **options) from error


def _now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _file_sha256(path):
    with open(path, "rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def _is_copy(path, item):
    return path.stat().st_size == item["bytes"] and _file_sha256(path) == item["sha256"]


def _location(value, label):
    _require(isinstance(value, (str, os.PathLike)), "invalid_request", f"{label} must be a path")
    path = Path(value)
    _require(path.is_absolute() and ".." not in path.parts and "\0" not in str(path), "invalid_request",
             f"{label} must be an absolute path without traversal")
    _require(Path(os.path.realpath(path)) == path, "invalid_request", f"{label} must not cross a symbolic link")
    return path


def _overlap(one, other):
    return one.is_relative_to(other) or other.is_relative_to(one)


def _pair(repository, runtime, prefix=""):
    repository, runtime = _location(repository, prefix + "repository"), _location(runtime, prefix + "runtime")
    _require(not _overlap(repository, runtime), "invalid_request", "The repository and runtime must be separate locations")
    return repository, runtime


def _git(root):
    return Git(root, private=True)


def _read_git(root, *args, lines=None, code="source_invalid"):
    with _failing(ContextError, code, ""):
        return _git(root).run(*args, data=None if lines is None else _lines(lines))


def _lines(names):
    return "".join(f"{name}\n" for name in names).encode()


def _evidence(barrier):
    check = getattr(barrier, "verify_active", None)
    _require(callable(check), "barrier_unproven", "Capture requires a writer barrier that can prove it is still active")
    with _failing(Exception, "barrier_unproven", "The writer barrier is not proven active"):
        evidence = check()
    try:
        json.dumps(evidence, sort_keys=True)
    except (TypeError, ValueError):
        return {}
    return dict(evidence) if isinstance(evidence, Mapping) else {}


def _entries(base, label, skip=None):
    result, failures = {}, []
    for parent, folders, files in os.walk(base, onerror=failures.append):
        if skip in folders and Path(parent) == base:
            folders.remove(skip)
        folders.sort()
        for name in (*folders, *sorted(files)):
            path = Path(parent, name)
            relative, info = path.relative_to(base).as_posix(), path.lstat()
            _require(stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode), "unclassified_authority",
                     f"{label} contains a link or special file: {relative}")
            result[relative] = info
    if failures:
        raise RecoveryError("source_unreadable", f"{label} cannot be read completely: {failures[0]}") from failures[0]
    return result


def _is_folder(info):
    return stat.S_ISDIR(info.st_mode)


def _classes(entries, folders, files):
    return {name: next((kind for kind, pattern in (folders if _is_folder(info) else files)
                        if re.fullmatch(pattern, name, re.DOTALL)), "unknown") for name, info in entries.items()}


def _require_git_directory(repository):
    with _failing(OSError, "source_invalid", "The repository has no readable .git directory"):
        info = os.lstat(repository / ".git")
    _require(_is_folder(info), "not_self_contained",
             "The Git directory is not inside the repository (a .git file or link points elsewhere)")


class _Source:
    def __init__(self, repository, runtime, host_locks=()):
        _require_git_directory(repository)
        self.entries = {"git": _entries(repository / ".git", "The Git directory"),
                        "runtime": _entries(runtime, "The runtime"),
                        "worktree": _entries(repository, "The checkout", ".git")}
        index = re.escape(Context(repository, runtime).index.path.name)
        self.classes = {"git": _classes(self.entries["git"], _GIT_FOLDERS, _GIT_FILES), "runtime": _classes(
            self.entries["runtime"], _RUNTIME_FOLDERS,
            (("lock", "|".join(map(re.escape, host_locks))), *_RUNTIME_FILES, ("derived", f"{index}(-[^/]*)?")))}
        for name in host_locks:
            # An advisory lock file is empty; one that holds bytes is something else.
            if name in self.entries["runtime"] and self.entries["runtime"][name].st_size:
                self.classes["runtime"][name] = "unknown"
        for code, kind, message in (
                ("source_changing", "busy", "A writer left an in-progress file; retry when it has finished"),
                ("not_self_contained", "forbidden", "The repository depends on storage outside its Git directory"),
                ("unclassified_authority", "unknown", "A file is neither Context authority nor owner-proven derived data")):
            found = sorted(f"{area}/{name}" for area, folder in ((".git", "git"), ("runtime", "runtime"))
                           for name, found in self.classes[folder].items() if found == kind)
            _require(not found, code, message, retryable=kind == "busy", details={"paths": found[:20]})

    def of(self, area, kind):
        return sorted(name for name, found in self.classes[area].items() if found == kind)

    def fingerprint(self, state):
        ignored = {"git": ("lock",), "runtime": ("lock", "derived", "transient"), "worktree": ()}
        # A folder's time also moves when a lock file appears in it.
        return digest({"state": state, "files": [
            [area, name, "dir"] if _is_folder(info) else [area, name, "file", info.st_size, info.st_mtime_ns, info.st_ino]
            for area, entries in self.entries.items() for name, info in sorted(entries.items())
            if self.classes.get(area, {}).get(name) not in ignored[area]]})


def _check_head(repository):
    _require((repository / ".git/HEAD").read_text(encoding="utf-8", errors="replace") == f"ref: {PUBLIC_REF}\n",
             "source_invalid", f"HEAD does not name {PUBLIC_REF}")


def _own_config(repository):
    """The repository's configuration, when it and the exclude file are only what the Context itself made."""
    git = repository / ".git"
    exclude = git / "info/exclude"
    lines = exclude.read_text(encoding="utf-8", errors="replace").splitlines() if exclude.exists() else ()
    _require(all(line.lstrip().startswith("#") or not line.strip() for line in lines), "unclassified_authority",
             "The Git exclude file hides paths from the Context checkout")
    with _failing(ContextError, "source_invalid", "The Git configuration cannot be read"):
        listed = _git(repository).run("config", "--file", str(git / "config"), "--list", "--null")
    items = (item.decode("utf-8", errors="replace").partition("\n") for item in listed.split(b"\0") if item)
    config = {name: value for name, _, value in items}
    extra = sorted(set(config) - _CONFIG)
    _require(not extra and config.get("core.repositoryformatversion") == "0" and config.get("core.bare") == "false",
             "unclassified_authority", "The Git configuration holds settings the Context did not create",
             details={"keys": extra})
    return config


def _refs(repository):
    output = _read_git(repository, "for-each-ref", "--format=%(refname)%00%(objectname)%00%(objecttype)").decode()
    refs = sorted((dict(zip(("name", "oid", "type"), line.split("\0"))) for line in output.splitlines()),
                  key=lambda ref: ref["name"])
    _require(any(ref["name"] == PUBLIC_REF for ref in refs), "source_invalid",
             f"The published ref {PUBLIC_REF} does not exist")
    return refs


def _object_types(repository, oids):
    rows = [line.split() for line in _read_git(repository, "cat-file", "--batch-check", lines=oids).decode().splitlines()
            ] if oids else []
    return {row[0]: row[1] for row in rows if len(row) == 3 and row[1] != "missing"}


def _tips(*groups):
    return sorted({item["oid"] for group in groups for item in group})


def _closure(repository, tips):
    output = _read_git(repository, "rev-list", "--objects", "--stdin", lines=tips, code="object_missing")
    return {line.split(" ", 1)[0] for line in output.decode().splitlines() if line}


def _closure_record(objects):
    return {"objects": len(objects), "sha256": sha256(_lines(sorted(objects)))}


def _object_names(value, member=None):
    if isinstance(value, dict):
        for name, held in value.items():
            yield from _object_names(held, name)
    elif isinstance(value, list):
        for held in value:
            yield from _object_names(held, member)
    elif matches(FULL_HASH, value):
        yield value, member


def _runtime_roots(repository, runtime, authority):
    required, named = set(), {}
    for name in authority:
        if name == "pending.json" or name.startswith("runs/") and name.endswith(".json"):
            with _failing((OSError, ValueError), "source_invalid",
                          f"Retained runtime evidence is unreadable or invalid: {name}"):
                value = json.loads((runtime / name).read_bytes())
            for oid, member in _object_names(value):
                named.setdefault(oid, {})[name] = None
                if member in _REQUIRED:
                    required.add(oid)
    types = _object_types(repository, sorted(named))
    missing = sorted(required - set(types))
    _require(not missing, "object_missing", "Retained runtime state names Git objects the repository does not have",
             details={"objects": missing[:20]})
    return [{"oid": oid, "type": kind, "referenced_by": list(named[oid])[:8]} for oid, kind in sorted(types.items())]


def _checkout_revision(repository, *revisions):
    """The first of ``revisions`` that the index holds. The working files may only lag it, not differ from it."""
    status = _read_git(repository, "--no-optional-locks", "status", "--porcelain=v1", "-z", "--no-renames",
                       "--untracked-files=all", "--ignored").decode("utf-8", errors="replace")
    staged = []
    for entry in filter(None, status.split("\0")):
        _require(entry[:2] not in ("??", "!!") and entry[1] == " ", "source_dirty",
                 "The Context checkout has external edits; preserve and resolve them first", details={"path": entry[3:]})
        staged.append(entry[3:])
    for revision in filter(None, dict.fromkeys(revisions)):
        if not _read_git(repository, "--no-optional-locks", "diff-index", "--cached", "--name-only", revision).strip():
            return revision
    raise RecoveryError("source_dirty", "The Context checkout does not match a published revision",
                        details={"staged": staged[:20]})


def _snapshot(repository, label):
    with _failing((ContextError, ValueError, KeyError), "source_invalid",
                  f"{label} failed the engine's format and event-integrity checks: "):
        git = _git(repository)
        return Snapshot(git, git.resolve())


def _check_job(job, snapshot, runtime):
    """The engine's checks of a pending job. One that is published already only awaits its cleanup, without its input."""
    Context._require_current_format(job)
    controlled.binding(job)
    if job.get("input_digest") is not None and job["id"] not in snapshot.events:
        path = runtime / "events" / job["id"] / "input.bin"
        _require(path.exists() and _file_sha256(path) == job["input_digest"], "source_invalid",
                 "The pending event's durable input is missing or does not match its digest")


def _pending_record(job):
    return job and {"event_id": job["id"], "phase": job.get("phase"), "base_revision": job.get("base_revision")}


def _check_outbox(snapshot, runtime, code):
    folder = runtime / "questions"
    for path in sorted(folder.iterdir()) if folder.is_dir() else ():
        with _failing((OSError, ValueError, KeyError, TypeError, ContextError), code,
                      f"The question outbox entry is invalid or does not match a published event: {path.name}"):
            value = json.loads(path.read_bytes())
            if value != {"format_version": FORMAT_VERSION, "event_id": path.stem, "questions": value["questions"],
                         "published_commit": snapshot.event_commits.get(path.stem)}:
                raise ValueError(path.name)
            questions.entries(value["questions"])


def _copy(source, target, mode=0o600):
    """Copy a file that must not change meanwhile, and return the ``bytes`` and ``sha256`` of what was copied."""
    def state():
        info = os.lstat(source)
        return info.st_size, info.st_mtime_ns, info.st_ino

    before, copied = state(), hashlib.sha256()
    private_files.make_private_folders(target.parent)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    with open(source, "rb") as reader, os.fdopen(os.open(target, flags, mode), "wb") as writer:
        while block := reader.read(1 << 20):
            copied.update(block)
            writer.write(block)
        writer.flush()
        os.fsync(writer.fileno())
    _require(state() == before, "source_changed", f"A source file changed while being captured: {source.name}", retryable=True)
    return {"bytes": before[0], "sha256": copied.hexdigest()}


def _markers(repository, runtime):
    result = {}
    for side, root, member, other in (("repository", repository, "runtime_root", runtime),
                                      ("runtime", runtime, "context_root", repository)):
        path, value = root / MARKERS[side], {member: str(other)}
        with _failing(Conflict, "invalid_ownership", ""):
            _require(check_ownership(path, value), "invalid_ownership", f"The ownership marker is missing: {path}")
        result[side] = {"path": MARKERS[side], "value": value, "sha256": _file_sha256(path)}
    return result


def _is_lock_name(name):
    return matches(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}\.lock", name) and name != "writer.lock"


def capture(repository, runtime, destination, *, barrier, runtime_locks=(), clock=_now):
    """Capture the pair into the new directory ``destination``, which appears only complete and verified.

    ``barrier.verify_active()`` must raise unless every writer is stopped; a mapping it returns is kept as evidence.
    ``runtime_locks`` names the host's own lock files directly in the runtime. They are held meanwhile but not captured.
    """
    host_locks = sorted(frozenset(runtime_locks), key=str)
    _require(all(map(_is_lock_name, host_locks)), "invalid_request",
             "A runtime lock must be a plain single-segment *.lock name")
    repository, runtime = _pair(repository, runtime)
    destination = _location(destination, "capture destination")
    _require(not os.path.lexists(destination) and destination.parent.is_dir(), "invalid_request",
             "The capture destination must be a new directory in an existing folder")
    for base, name in ((repository, "repository"), (runtime, "runtime")):
        _require(base.is_dir() and not destination.is_relative_to(base), "invalid_request",
                 f"The {name} must exist and must not contain the capture")
    _require_git_directory(repository)
    evidence = _evidence(barrier)
    temporary = Path(private_files.make_temporary_folder(destination.parent, prefix=".context-capture-"))
    try:
        markers = _markers(repository, runtime)
        with ExitStack() as held:
            # Every writer takes its locks in this order.
            with _failing(Conflict, "writer_active", "A Context writer or propagation is running", retryable=True):
                for path in (repository / ".git/qorqut-context/propagation.lock",
                             repository / ".git/qorqut-context/writer.lock", runtime / "writer.lock",
                             *(runtime / name for name in host_locks if (runtime / name).is_file())):
                    held.enter_context(file_lock(path))
            manifest = {**_capture(repository, runtime, temporary, host_locks, markers), "captured_at": clock(),
                        "barrier": {"before": evidence, "after": _evidence(barrier)}}
        data = encode(manifest)
        atomic_write(temporary / MANIFEST, data)
        result = verify(temporary, expected_manifest_sha256=sha256(data))
        private_files.sync_folder(temporary)
        os.rename(temporary, destination)
        private_files.sync_folder(destination.parent)
        return result
    finally:
        if temporary.exists():
            shutil.rmtree(temporary)


def _capture(repository, runtime, target, host_locks, markers):
    source = _Source(repository, runtime, host_locks)
    _check_head(repository)
    config, refs = _own_config(repository), _refs(repository)
    # A missing object is reported as such here, before the engine reads the history.
    reachable = _closure(repository, _tips(refs))
    snapshot = _snapshot(repository, "The published history")
    head, pending, job = snapshot.revision, runtime / "pending.json", None
    if pending.exists():
        job = json.loads(pending.read_bytes())
        with _failing(ContextError, "source_invalid", "The pending job failed the engine's checks: "):
            _check_job(job, snapshot, runtime)
    _check_outbox(snapshot, runtime, "source_invalid")
    checkout = _checkout_revision(repository, head, job and job.get("base_revision"))
    roots = [root for root in _runtime_roots(repository, runtime, source.of("runtime", "authority"))
             if root["oid"] not in reachable]
    tips = _tips(refs, roots)
    closure = _closure(repository, tips) if roots else reachable

    def fingerprint(source, refs):
        return source.fingerprint({"refs": refs, "head": head, "checkout": checkout, "roots": _tips(roots),
                                   "pending": _file_sha256(pending) if job else None})

    before = fingerprint(source, refs)
    pack = target / PACK
    pack.parent.mkdir(mode=0o700)
    with open(pack, "xb") as handle:
        with _failing(ContextError, "object_missing", "The object closure cannot be packed: "):
            _git(repository).stream("pack-objects", "--revs", "--stdout", output=handle, data=_lines(tips))
        handle.flush()
        os.fsync(handle.fileno())
    private_files.set_private(pack)
    logs = [{"path": name.removeprefix("logs/"), **_copy(repository / ".git" / name, target / "git" / name)}
            for name in source.of("git", "log")]
    entries = source.entries["runtime"]
    modes = {name: private_files.mode_of(info, mask=0o7777) for name, info in entries.items()}
    files = [{"path": name, **_copy(runtime / name, target / RUNTIME_ROOT / name), "mode": modes[name]}
             for name in source.of("runtime", "authority")]
    _require(fingerprint(_Source(repository, runtime, host_locks), _refs(repository)) == before, "source_changed",
             "The Context changed while it was being captured", retryable=True)
    return {
        "format": FORMAT, "format_version": VERSION, "complete": True,
        "component": {"name": COMPONENT, "context_format": snapshot.format_version, "published_ref": PUBLIC_REF},
        "source": {"repository": str(repository), "runtime": str(runtime), "ownership": markers},
        "cutoffs": {"published_commit": head, "events": len(snapshot.events), "pending_event": job and job["id"],
                    "usage_receipts": sum("/calls/" in item["path"] for item in files)},
        "git": {"head": PUBLIC_REF, "published_commit": head, "checkout_revision": checkout, "refs": refs,
                "runtime_only_roots": roots, "closure": _closure_record(closure), "logs": logs, "config": config,
                "pack": {"path": PACK, "bytes": pack.stat().st_size, "sha256": _file_sha256(pack)}},
        "runtime": {"files": files, "locks": host_locks, "pending": _pending_record(job),
                    "directories": [{"path": name, "mode": modes[name]} for name in source.of("runtime", "dir")]},
        "derived": [*({"area": "git", "path": name,
                       "reason": "template, accelerator or index Git rebuilds from the objects"}
                      for name in source.of("git", "derived")),
                    *({"area": "runtime", "path": name, "owner": "qorqut_context.search.SQLiteIndex",
                       "reason": "disposable search index; rebuilt from the published revision"}
                      for name in source.of("runtime", "derived"))],
        "transient": [{"area": "runtime", "path": name, "bytes": entries[name].st_size}
                      for name in source.of("runtime", "transient")],
        "fingerprint": {"before": before, "after": before}}


def _summary(manifest, manifest_sha256):
    git, cutoffs = manifest["git"], manifest["cutoffs"]
    return {"component": COMPONENT, "format": manifest["format"], "format_version": manifest["format_version"],
            "manifest_sha256": manifest_sha256, "captured_at": manifest["captured_at"],
            "source_repository": manifest["source"]["repository"], "source_runtime": manifest["source"]["runtime"],
            "published_commit": git["published_commit"], "events": cutoffs["events"],
            "pending_event": cutoffs["pending_event"], "closure_sha256": git["closure"]["sha256"],
            "closure_objects": git["closure"]["objects"], "runtime_files": len(manifest["runtime"]["files"]),
            "complete": manifest["complete"]}


def _owns_itself(source):
    return ([source["ownership"][side]["value"] for side in MARKERS]
            == [{"runtime_root": source["runtime"]}, {"context_root": source["repository"]}])


def _checked_manifest(manifest):
    with _failing((KeyError, TypeError, ValueError), "invalid_capture",
                  "The capture manifest is not a complete current-format manifest"):
        source, git, runtime, component = (manifest[name] for name in ("source", "git", "runtime", "component"))
        version, prints, host_locks = component["context_format"], manifest["fingerprint"], runtime["locks"]
        if not (
                [manifest["format"], manifest["format_version"]] == [FORMAT, VERSION] and manifest["complete"] is True
                and component == {"name": COMPONENT, "context_format": version, "published_ref": PUBLIC_REF}
                and type(version) is int and version in READABLE_VERSIONS and prints["before"] == prints["after"]
                and all(isinstance(source[side], str) and os.path.isabs(source[side]) for side in MARKERS)
                and _owns_itself(source) and git["head"] == PUBLIC_REF and matches(FULL_HASH, git["checkout_revision"])
                and git["published_commit"] == {ref["name"]: ref["oid"] for ref in git["refs"]}[PUBLIC_REF]
                and all(not Path(item["path"]).is_absolute() and ".." not in Path(item["path"]).parts
                        and isinstance(item["bytes"], int) and matches("[0-9a-f]{64}", item["sha256"])
                        for item in (*git["logs"], *runtime["files"]))
                and isinstance(host_locks, list) and host_locks == sorted(set(host_locks))
                and all(map(_is_lock_name, host_locks))):
            raise ValueError(MANIFEST)
    return manifest


def verify(directory, *, expected_manifest_sha256):
    directory = _location(directory, "capture directory")
    _require(matches("[0-9a-f]{64}", expected_manifest_sha256), "invalid_request",
             "Verification requires the recorded manifest digest")
    with _failing((OSError, ValueError, KeyError, TypeError), "invalid_capture",
                  "The capture cannot be read as a complete component: "):
        _require(directory.is_dir(), "invalid_capture", "The capture directory is missing")
        data = (directory / MANIFEST).read_bytes()
        _require(sha256(data) == expected_manifest_sha256, "invalid_capture",
                 "The capture manifest does not match its recorded digest")
        manifest = _checked_manifest(json.loads(data))
        parts = [(PACK, "The captured object pack was modified", manifest["git"]["pack"]), *(
            (f"{root}/{item['path']}", f"A captured {name} was modified: {item['path']}", item)
            for root, name, items in ((RUNTIME_ROOT, "runtime file", manifest["runtime"]["files"]),
                                      (LOG_ROOT, "Git log", manifest["git"]["logs"])) for item in items)]
        found = {name for name, info in _entries(directory, "The capture").items() if not _is_folder(info)}
        expected = {MANIFEST, *(path for path, _, _ in parts)}
        _require(found == expected, "invalid_capture", "The capture holds missing or unexpected files", details={
            "missing": sorted(expected - found)[:20], "unexpected": sorted(found - expected)[:20]})
        for path, message, item in parts:
            _require(_is_copy(directory / path, item), "invalid_capture", message)
        with private_files.temporary_folder(prefix="qorqut-context-verify-") as scratch:
            repository = Path(scratch) / "repository"
            _build_git(directory, manifest, repository)
            _check_content(repository, directory / RUNTIME_ROOT, manifest)
        return _summary(manifest, expected_manifest_sha256)


def _build_git(directory, manifest, repository):
    private_files.make_private_folders(repository)
    git = _git(repository)
    with _failing(ContextError, "invalid_capture", "The captured objects are not a valid self-contained repository: "):
        git.run("init", "-b", "main")
        git.run("index-pack", "--stdin", "--strict", data=(directory / PACK).read_bytes())
        types = _object_types(repository, _tips(manifest["git"]["refs"]))
        for ref in manifest["git"]["refs"]:
            _require(types.get(ref["oid"]) == ref["type"], "invalid_capture",
                     f"The captured pack lacks the object of {ref['name']}")
            git.run("update-ref", ref["name"], ref["oid"])
        git.run("symbolic-ref", "HEAD", PUBLIC_REF)
    logs = repository / ".git/logs"
    shutil.rmtree(logs, ignore_errors=True)
    for item in manifest["git"]["logs"]:
        path = logs / item["path"]
        private_files.make_private_folders(path.parent)
        with open(directory / LOG_ROOT / item["path"], "rb") as reader, \
                os.fdopen(private_files.create_file(path.parent, path.name), "wb") as writer:
            shutil.copyfileobj(reader, writer)


def _check_content(repository, runtime, manifest):
    git, refs = manifest["git"], _refs(repository)
    _require(refs == git["refs"], "invalid_capture", "The restored refs differ from the manifest")
    roots = git["runtime_only_roots"]
    types = _object_types(repository, _tips(roots))
    for root in roots:
        _require(types.get(root["oid"]) == root["type"], "object_missing",
                 "An object held only by retained runtime state is missing", details={"object": root["oid"]})
    _require(_closure_record(_closure(repository, _tips(refs, roots))) == git["closure"], "invalid_capture",
             "The object closure differs from the manifest")
    with _failing(ContextError, "invalid_capture", "The repository failed the strict object check: "):
        _git(repository).run("fsck", "--strict", "--no-dangling")
    snapshot = _snapshot(repository, "The captured history")
    _require(snapshot.format_version == manifest["component"]["context_format"], "invalid_capture",
             "The manifest's Context format differs from the captured head snapshot")
    _check_outbox(snapshot, runtime, "invalid_capture")
    pending, job = runtime / "pending.json", None
    if manifest["runtime"]["pending"] is not None or pending.exists():
        with _failing((OSError, ValueError, ContextError), "invalid_capture",
                      "The pending job failed the engine's checks: "):
            job = json.loads(pending.read_bytes())
            _check_job(job, snapshot, runtime)
    _require(_pending_record(job) == manifest["runtime"]["pending"], "invalid_capture",
             "The pending job differs from the manifest")


def _check_pair(repository, runtime, manifest):
    repository, runtime = _pair(repository, runtime)
    markers, git, files = _markers(repository, runtime), manifest["git"], manifest["runtime"]["files"]
    source, checkout = _Source(repository, runtime, manifest["runtime"]["locks"]), git["checkout_revision"]
    _check_head(repository)
    _check_content(repository, runtime, manifest)
    _require(_checkout_revision(repository, git["published_commit"], checkout) == checkout, "restore_incomplete",
             "The checkout differs from the captured checkout revision")
    for item in files:
        path = runtime / item["path"]
        _require(path.is_file() and _is_copy(path, item), "restore_incomplete",
                 f"A runtime file differs from the capture: {item['path']}")
    _require(set(source.of("runtime", "authority")) == {item["path"] for item in files}, "restore_incomplete",
             "The runtime holds authority files the capture does not")
    return {"repository": str(repository), "runtime": str(runtime), "published_commit": git["published_commit"],
            "checkout_revision": checkout, "ownership": markers, "closure_sha256": git["closure"]["sha256"],
            "runtime_files": len(files)}


def _require_empty(path, label):
    _require(not path.is_symlink() and (not path.exists() or path.is_dir() and not any(path.iterdir())), "invalid_target",
             f"The {label} target must be a new or empty directory")


def _runtime_digest(runtime):
    return digest([[name, info.st_size, _file_sha256(runtime / name)]
                   for name, info in sorted(_entries(runtime, "The staged runtime").items()) if not _is_folder(info)])


class _Restore:
    """One restore, which its journal beside the target repository lets a later call complete after an interruption."""

    def __init__(self, directory, manifest, manifest_sha256, repository, runtime):
        self.directory, self.manifest, self.manifest_sha256 = directory, manifest, manifest_sha256
        self.repository, self.runtime = repository, runtime
        self.targets = {"repository": repository, "runtime": runtime}
        self.journal_path = repository.with_name(f".{repository.name}.context-restore.json")
        self.staging = {side: path.with_name(f".{path.name}.restoring") for side, path in self.targets.items()}
        self.locks = {side: path.with_name(f".{path.name}.context-restore.lock") for side, path in self.targets.items()}

    def checkpoint(self, phase):
        """Called at every step, so that a subclass can interrupt a restore there."""

    def run(self):
        named = {"capture": self.directory, **self.targets, "journal": self.journal_path,
                 **{f"{side} lock": path for side, path in self.locks.items()},
                 **{f"{side} staging": path for side, path in self.staging.items()}}
        for (first, one), (second, other) in combinations(named.items(), 2):
            _require(not _overlap(one, other), "invalid_target", f"The restore {first} and {second} locations overlap")
        if not self.journal_path.exists():
            self._require_empty_targets()
        for path in self.targets.values():
            private_files.make_private_folders(path.parent)
        with ExitStack() as held:
            for path in sorted(set(self.locks.values()), key=str):
                self._lock(held, path)
            return self._run()

    def _require_empty_targets(self):
        for side, path in self.targets.items():
            _require_empty(path, side)

    @staticmethod
    def _lock(held, path):
        with _failing(OSError, "restore_conflict", "A restore lock location is not usable; it was left untouched"):
            handle = locks.open_lock(path.parent, path.name)
        held.callback(handle.close)
        _require(stat.S_ISREG(os.fstat(handle.descriptor).st_mode), "restore_conflict",
                 "A restore lock location is not a regular file; it was left untouched")
        with _failing(BlockingIOError, "restore_conflict", "Another restore owns this location", retryable=True):
            handle.acquire(exclusive=True, wait=False)

    def _journal(self):
        _require(not self.journal_path.is_symlink(), "restore_conflict",
                 "The restore journal is a symbolic link; it was left untouched")
        if not self.journal_path.exists():
            return None
        with _failing((OSError, ValueError), "restore_conflict",
                      "The restore journal is unreadable; it was left untouched"):
            value = json.loads(self.journal_path.read_bytes())
        _require(isinstance(value, dict) and value.get("format") == RESTORE_FORMAT and value.get("phase") in PHASES,
                 "restore_conflict", "The restore journal is not a current-format journal; it was left untouched")
        return value

    def _save(self, journal, phase, **evidence):
        journal["phase"] = phase
        journal["evidence"].update(evidence)
        atomic_write(self.journal_path, encode(journal))

    def _run(self):
        journal = self._journal()
        identity = {"format": RESTORE_FORMAT, "version": VERSION, "manifest_sha256": self.manifest_sha256,
                    "target": {side: str(path) for side, path in self.targets.items()},
                    "staging": {side: str(path) for side, path in self.staging.items()}}
        if journal and journal["phase"] == "complete" and not any(path.exists() for path in self.targets.values()):
            journal = None  # What that finished restore made was removed since, on purpose.
        if journal is None:
            self._require_empty_targets()
            present = [str(path) for path in self.staging.values() if os.path.lexists(path)]
            _require(not present, "restore_conflict", "A restore staging location already exists and this restore does not own "
                     "it; it was left untouched", details={"paths": present})
            journal = {**identity, "evidence": {}}
            self._save(journal, "started")
        _require({name: journal.get(name) for name in identity} == identity, "restore_conflict",
                 "A different capture or target owns this restore location; it was not modified")
        self._account_for_renames(journal)
        resumed = journal["phase"] == "complete"
        if journal["phase"] in ("started", "staged", "bound"):
            # Nothing is installed yet, and what the journal names as staging is this restore's own.
            for path in self.targets.values():
                _require_empty(path, "restore")
            self._stage(journal)
            staged = self.staging["runtime"].is_dir() and self.staging["repository"].is_dir() and self._is_bound(
                self.staging["runtime"], journal)
            _require(staged, "restore_incomplete",
                     "The staged restore no longer matches its journal; nothing was installed")
            self._install("runtime", journal)
        if journal["phase"] == "runtime_installed":
            self._install_repository(journal)
        return self._finish(journal, resumed=resumed)

    def _install_repository(self, journal):
        _require(self.runtime.is_dir() and self._is_bound(self.runtime, journal), "restore_incomplete",
                 "The installed runtime no longer matches its journal; the partial restore was left in place")
        _require(self.staging["repository"].is_dir(), "restore_incomplete",
                 "The staged repository is missing; the partial restore was left in place")
        self._install("repository", journal)

    def _finish(self, journal, *, resumed):
        report = _check_pair(self.repository, self.runtime, self.manifest)
        if not resumed:
            self._save(journal, "complete", published_commit=report["published_commit"])
        source = self.manifest["source"]
        return {**report, "status": "restored", "resumed": resumed, "manifest_sha256": self.manifest_sha256,
                "pending_event": self.manifest["cutoffs"]["pending_event"], "source_repository": source["repository"],
                "source_runtime": source["runtime"], "journal": str(self.journal_path)}

    @staticmethod
    def _is_bound(runtime, journal):
        return _runtime_digest(runtime) == journal["evidence"]["bound_runtime_sha256"]

    def _account_for_renames(self, journal):
        """Journal a rename that an interruption left without its entry."""
        if journal["phase"] == "bound" and not self.staging["runtime"].exists() and self.runtime.exists():
            _require(self._is_bound(self.runtime, journal) and self.staging["repository"].is_dir(), "restore_incomplete",
                     "The installed runtime does not match its journal; the partial restore was left in place")
            self._save(journal, "runtime_installed")
        if journal["phase"] == "runtime_installed" and not self.staging["repository"].exists() and self.repository.exists():
            self._save(journal, "repository_installed")

    def _stage(self, journal):
        """The ownership markers are written last, so that nothing unchecked can be opened as a Context."""
        for path in self.staging.values():
            _require(not path.is_symlink() and (path.is_dir() or not path.exists()), "restore_conflict",
                     "A restore staging location is not a directory; it was left untouched")
            if path.exists():
                shutil.rmtree(path)
        self.checkpoint("before_staging")
        repository, runtime = self.staging["repository"], self.staging["runtime"]
        _build_git(self.directory, self.manifest, repository)
        with _failing(ContextError, "restore_incomplete", "The captured checkout cannot be reproduced: "):
            _git(repository).checkout(None, self.manifest["git"]["checkout_revision"])
        runtime.mkdir(mode=0o700)
        folders, files = self.manifest["runtime"]["directories"], self.manifest["runtime"]["files"]
        for item in folders:
            private_files.make_private_folders(runtime / item["path"])
        for item in files:
            copied = _copy(self.directory / RUNTIME_ROOT / item["path"], runtime / item["path"], item["mode"] or 0o600)
            _require(copied.items() <= item.items(), "invalid_capture",
                     f"A captured runtime file changed during restore: {item['path']}")
        for item in folders:
            private_files.set_private(runtime / item["path"], mode=item["mode"])
        private_files.set_private(runtime, mode=0o700)
        _check_content(repository, runtime, self.manifest)
        self._save(journal, "staged", staged_closure_sha256=self.manifest["git"]["closure"]["sha256"])
        self.checkpoint("staged")
        _require(_owns_itself(self.manifest["source"]), "invalid_ownership",
                 "The captured ownership pair is not self-consistent")
        # Made here because atomic_write would make the folder under the umask.
        private_files.make_private_folders((repository / MARKERS["repository"]).parent)
        atomic_write(repository / MARKERS["repository"], encode({"runtime_root": str(self.runtime)}))
        atomic_write(runtime / MARKERS["runtime"], encode({"context_root": str(self.repository)}))
        bound = _runtime_digest(runtime)
        _require(journal["evidence"].setdefault("bound_runtime_sha256", bound) == bound, "restore_conflict",
                 "Rebuilding the staged runtime did not reproduce its journaled checksum")
        self._save(journal, "bound")
        self.checkpoint("bound")

    def _install(self, side, journal):
        os.rename(self.staging[side], self.targets[side])
        private_files.sync_folder(self.targets[side].parent)
        self.checkpoint(f"{side}_renamed")
        self._save(journal, f"{side}_installed")
        self.checkpoint(f"{side}_installed")


def restore(directory, *, target_repository, target_runtime, expected_manifest_sha256, _restore=_Restore):
    """Restore into two new or empty locations, the runtime first, or complete an interrupted restore of the same."""
    directory = _location(directory, "capture directory")
    repository, runtime = _pair(target_repository, target_runtime, "target ")
    for target, label in ((repository, "repository"), (runtime, "runtime")):
        _require(not _overlap(target, directory), "invalid_target", f"The {label} target must be separate from the capture")
    verify(directory, expected_manifest_sha256=expected_manifest_sha256)
    manifest = _checked_manifest(json.loads((directory / MANIFEST).read_bytes()))
    return _restore(directory, manifest, expected_manifest_sha256, repository, runtime).run()
