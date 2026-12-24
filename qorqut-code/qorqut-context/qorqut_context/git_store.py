"""Git is the publication boundary; working files are never read as a snapshot."""
from __future__ import annotations

from collections import OrderedDict
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import threading

from qorqut_system import platform, private_files

from . import controlled
from .input_modes import ACTION, GENERAL
from .schema import (Conflict, ContextError, GRAPH_KINDS, RECORD_KINDS, identifier, note_record,
                     record_path)

PUBLIC_REF = "refs/heads/main"
FORMAT_VERSION = 3
LEGACY_VERSION = 2
READABLE_VERSIONS = (LEGACY_VERSION, FORMAT_VERSION)
CONFIG_PATH = "graph/config.json"
CURRENT_CONFIG = {"format_version": FORMAT_VERSION, "published_ref": PUBLIC_REF}
INPUT_MODES = (GENERAL, ACTION)
OBJECT_ID = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
KEPT_BYTES = 64 * 1024 * 1024


class _Kept:
    """What full Git object IDs name, kept in memory so that Git is not started again to read the same thing.

    A full commit ID names one tree and one history, and a full blob ID names one content, in any repository and at
    any time. So the files of a commit, the bytes a path holds in a commit and the commits that introduced its events
    are read from Git once and then answered from here; nothing that depends on a ref, on the working tree or on an
    abbreviated or symbolic revision is ever kept. Building a published view asks Git for the same commits again on
    every use (one Git process per event), which is what this removes; the view that is built is the same.

    The values are immutable (bytes, tuples). The least recently used are dropped beyond ``limit`` bytes, and a value
    larger than the limit is simply not kept. One instance serves every repository of the process: the keys are IDs.
    """

    def __init__(self, limit: int = KEPT_BYTES):
        self.limit = limit
        self._items: OrderedDict = OrderedDict()
        self._size = 0
        self._guard = threading.Lock()

    def get(self, key, missing=None):
        with self._guard:
            try:
                value, _ = self._items[key]
            except KeyError:
                return missing
            self._items.move_to_end(key)
            return value

    def put(self, key, value, size: int) -> None:
        size += 64
        with self._guard:
            previous = self._items.pop(key, None)
            if previous is not None:
                self._size -= previous[1]
            if size > self.limit:
                return
            self._items[key] = (value, size)
            self._size += size
            while self._size > self.limit:
                _, (_, dropped) = self._items.popitem(last=False)
                self._size -= dropped

    def clear(self) -> None:
        with self._guard:
            self._items.clear()
            self._size = 0


KEPT = _Kept()
_ABSENT = object()


def full_id(revision) -> bool:
    return isinstance(revision, str) and OBJECT_ID.fullmatch(revision) is not None


_GLOBAL_CONFIGS = ("/etc/gitconfig",)


def _stat_key(path, follow=False):
    try:
        found = os.stat(path) if follow else os.lstat(path)
    except FileNotFoundError:
        return None
    return (found.st_dev, found.st_ino, found.st_mode, private_files.owner_of(found), found.st_size, found.st_mtime_ns)


def _read_small(path):
    """The bytes of a small file, ``None`` when absent; ``OSError`` for anything else."""
    try:
        return Path(path).read_bytes()
    except FileNotFoundError:
        return None


def published_ref_signature(root) -> tuple | None:
    """What Git reads to answer "the top level of ``root`` and the commit ``PUBLIC_REF`` names", without starting Git.

    Equal signatures mean Git would answer the same, so a caller may keep an earlier answer. ``None`` means the layout is
    one this cannot vouch for cheaply (a ``.git`` file or linked worktree, reftable refs, a symbolic branch ref, a
    configuration ``include``, an unreadable file); the caller then asks Git every time. Ref files are replaced by Git,
    never edited in place, so a ref update always changes the inode or the content seen here."""
    root = Path(root)
    dot_git = root / ".git"
    try:
        top, directory = os.lstat(root), os.lstat(dot_git)
        if not stat.S_ISDIR(directory.st_mode) or os.path.lexists(dot_git / "commondir") \
                or os.path.lexists(dot_git / "reftable"):
            return None
        branch = _read_small(dot_git / PUBLIC_REF)
        if branch is not None and branch.startswith(b"ref:"):
            return None
        home = os.environ.get("HOME", "")
        xdg = os.environ.get("XDG_CONFIG_HOME") or (os.path.join(home, ".config") if home else "")
        configs = [dot_git / "config", dot_git / "config.worktree", *_GLOBAL_CONFIGS]
        configs += [os.path.join(home, ".gitconfig")] if home else []
        configs += [os.path.join(xdg, "git", "config")] if xdg else []
        texts = tuple(_read_small(path) for path in configs)
        if any(text is not None and b"include" in text.lower() for text in texts):
            return None
        executable = shutil.which("git")
        return ((top.st_dev, top.st_ino, top.st_mode, private_files.owner_of(top)),
                (directory.st_dev, directory.st_ino, directory.st_mode, private_files.owner_of(directory)),
                _stat_key(dot_git / "HEAD"), branch, _stat_key(dot_git / "packed-refs"), texts,
                executable, _stat_key(executable, follow=True) if executable else None)
    except OSError:
        return None


class Git:
    def __init__(self, root: Path, *, private: bool = False):
        self.root = root
        # ``private``: what this Git makes is owner-only, whatever the umask of this process. Windows has no umask.
        self._child = {"umask": 0o077} if private and platform.family() != "windows" else {}

    def _invocation(self, args, env):
        environment = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        environment.update(env or {})
        command = ["git", "-C", str(self.root), "-c", "core.autocrlf=false",
                   "-c", "core.attributesFile=/dev/null", "-c", "core.hooksPath=/dev/null",
                   "-c", "user.name=Qorqut Context", "-c", "user.email=context@qorqut.invalid",
                   *args]
        return command, environment

    def run(self, *args, data: bytes | None = None, env: dict | None = None,
            check: bool = True) -> bytes:
        command, environment = self._invocation(args, env)
        result = subprocess.run(command, input=data, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, env=environment, **self._child)
        if check and result.returncode:
            raise ContextError(f"Git {args[0]} failed: {result.stderr.decode(errors='replace').strip()}")
        return result.stdout

    def stream(self, *args, output, data: bytes | None = None, env: dict | None = None) -> None:
        """Run Git with the same fixed configuration, writing its standard output to the open binary file ``output``."""
        command, environment = self._invocation(args, env)
        result = subprocess.run(command, input=data, stdout=output, stderr=subprocess.PIPE, env=environment,
                                **self._child)
        if result.returncode:
            raise ContextError(f"Git {args[0]} failed: {result.stderr.decode(errors='replace').strip()}")

    def head(self) -> str:
        return self.run("rev-parse", "--verify", PUBLIC_REF).decode().strip()

    def common_directory(self) -> Path:
        return Path(self.run("rev-parse", "--path-format=absolute", "--git-common-dir")
                    .decode().strip()).resolve()

    def resolve(self, revision: str | None = None) -> str:
        head = self.head()
        revision = revision or head
        if not isinstance(revision, str):
            raise ContextError("revision must be a Git revision string")
        commit = self.run("rev-parse", "--verify", "--end-of-options",
                          revision + "^{commit}").decode().strip()
        # Only published history is a source of evidence or queryable snapshots.
        self.run("merge-base", "--is-ancestor", commit, head)
        return commit

    def files(self, revision: str) -> dict[str, bytes]:
        return self._blobs(self._listing(revision))

    def _listing(self, revision: str) -> list[tuple[str, bytes]]:
        """Every ``(path, blob ID)`` of ``revision``; kept when ``revision`` is a full commit ID."""
        key = ("files", revision) if full_id(revision) else None
        kept = KEPT.get(key) if key else None
        if kept is None:
            kept = tuple(self._entries(self.run("ls-tree", "-r", "-z", revision)))
            if key:
                KEPT.put(key, kept, sum(len(path) + len(oid) + 120 for path, oid in kept))
        return list(kept)

    def read(self, revision: str, paths) -> dict[str, bytes | None]:
        """The exact bytes each named path holds at ``revision``, ``None`` where it is absent."""
        wanted = sorted(set(paths))
        if not wanted:
            return {}
        keep, located, asked = full_id(revision), {}, []
        for path in wanted:
            kept = KEPT.get(("path", revision, path), _ABSENT) if keep else _ABSENT
            if kept is _ABSENT:
                asked.append(path)
            else:
                located[path] = kept
        if asked:
            listed = dict(self._entries(self.run("ls-tree", "-r", "-z", revision, "--", *asked)))
            for path in asked:
                located[path] = listed.get(path)
                if keep:
                    KEPT.put(("path", revision, path), located[path], len(path) + 160)
        found = self._blobs([(path, oid) for path, oid in located.items() if oid is not None])
        return {path: found.get(path) for path in wanted}

    def blobs_at(self, commits, path: str) -> dict[str, bytes | None]:
        """The exact bytes ``path`` holds in each commit, ``None`` where absent, in one Git call."""
        return {commit: content for (commit, _), content in self.at([(commit, path) for commit in set(commits)]).items()}

    def at(self, pairs) -> dict[tuple[str, str], bytes | None]:
        """The exact bytes of each ``(commit, path)``, ``None`` where the commit has nothing at that path, in one Git
        call for all that are not kept. A pair is kept when its commit is a full ID."""
        pairs = sorted(set(pairs))
        result, asked = {}, []
        for pair in pairs:
            kept = KEPT.get(("at", *pair), _ABSENT) if full_id(pair[0]) else _ABSENT
            if kept is _ABSENT:
                asked.append(pair)
            else:
                result[pair] = kept
        if asked:
            for commit, path in asked:
                if "\n" in commit or "\n" in path:
                    raise ContextError("A Git revision or path cannot contain a line break")
            batch = self.run("cat-file", "--batch", data=b"".join(f"{commit}:{path}\n".encode() for commit, path in asked))
            offset = 0
            for pair in asked:
                end = batch.index(b"\n", offset)
                header = batch[offset:end].split()
                if header[-1] == b"missing":
                    content, offset = None, end + 1
                else:
                    start, length = end + 1, int(header[2])
                    content, offset = batch[start:start + length], start + length + 1
                result[pair] = content
                # Nothing at that name may also mean the commit itself is not here (yet), so only content is kept.
                if content is not None and full_id(pair[0]):
                    KEPT.put(("at", *pair), content, len(pair[1]) + len(content) + 120)
        return {pair: result[pair] for pair in pairs}

    @staticmethod
    def _entries(output: bytes) -> list[tuple[str, bytes]]:
        objects = []
        for entry in output.split(b"\0"):
            if not entry:
                continue
            header, path = entry.split(b"\t", 1)
            mode, kind, oid = header.split()
            if kind != b"blob" or mode != b"100644":
                raise ContextError("Context snapshots may contain only regular non-executable files")
            objects.append((path.decode("utf-8"), oid))
        return objects

    def _blobs(self, objects: list[tuple[str, bytes]]) -> dict[str, bytes]:
        """The content of each listed blob by its path; a blob is read from Git once and then kept by its ID."""
        if not objects:
            return {}
        contents, asked = {}, []
        for _, oid in objects:
            if oid in contents:
                continue
            kept = KEPT.get(("blob", oid))
            if kept is None:
                asked.append(oid)
            contents[oid] = kept
        if asked:
            batch = self.run("cat-file", "--batch", data=b"".join(oid + b"\n" for oid in asked))
            offset = 0
            for oid in asked:
                end = batch.index(b"\n", offset)
                _, kind, size = batch[offset:end].split()
                if kind != b"blob":
                    raise ContextError("Expected a Git blob")
                start, length = end + 1, int(size)
                contents[oid] = batch[start:start + length]
                offset = start + length + 1
                KEPT.put(("blob", oid), contents[oid], length + 120)
        return {path: contents[oid] for path, oid in objects}

    def event_commits(self, revision: str) -> dict[str, str]:
        """``{event ID: the commit that added it}`` in publication order; kept when ``revision`` is a full commit ID."""
        key = ("events", revision) if full_id(revision) else None
        kept = KEPT.get(key) if key else None
        if kept is None:
            kept = tuple(self._event_commits(revision).items())
            if key:
                KEPT.put(key, kept, sum(len(event) + len(commit) + 160 for event, commit in kept))
        return dict(kept)

    def _event_commits(self, revision: str) -> dict[str, str]:
        output = self.run("log", "--reverse", "--format=COMMIT:%H", "--name-only",
                          "--diff-filter=A", revision, "--", "graph/events/").decode()
        current, result = None, {}
        for line in output.splitlines():
            if line.startswith("COMMIT:"):
                current = line[7:]
            elif line.startswith("graph/events/"):
                event_id = Path(line).stem
                if event_id in result:
                    raise ContextError("An immutable event ID was reintroduced")
                result[event_id] = current
        return result

    def require_clean(self):
        if self.run("status", "--porcelain", "--untracked-files=all", "--ignored").strip():
            raise Conflict("The context checkout has external edits; preserve and resolve them first")

    def commit(self, files: dict[str, bytes | None], runtime: Path, base: str | None,
               message: str) -> str:
        descriptor, name = private_files.make_temporary_file(runtime, prefix="git-index-")
        os.close(descriptor)
        os.unlink(name)  # Git expects either a valid index or no file.
        env = {"GIT_INDEX_FILE": name}
        try:
            self.run("read-tree", base or "--empty", env=env)
            for path, content in sorted(files.items()):
                if content is None:
                    self.run("update-index", "--force-remove", "--", path, env=env)
                else:
                    oid = self.run("hash-object", "-w", "--stdin", data=content).decode().strip()
                    self.run("update-index", "--add", "--cacheinfo", "100644", oid, path, env=env)
            tree = self.run("write-tree", env=env).decode().strip()
            args = ["commit-tree", tree]
            if base:
                args += ["-p", base]
            return self.run(*args, data=(message + "\n").encode()).decode().strip()
        finally:
            for candidate in (name, name + ".lock"):
                Path(candidate).unlink(missing_ok=True)

    def publish(self, commit: str, base: str | None):
        try:
            self.run("update-ref", PUBLIC_REF, commit, base or "0" * len(commit))
        except ContextError as error:
            raise Conflict("Publication base changed; the draft has been retained") from error

    def checkout(self, base: str | None, commit: str):
        if base:
            self._reconcile_checkout_index(base, commit)
        else:
            base = self.run("mktree", data=b"").decode().strip()
        # Initialization and recovery both refuse overlapping external edits.
        self.run("read-tree", "-m", "-u", base, commit)

    def _working_matches(self, path: str, entry):
        file = self.root / path
        for parent in file.parents:
            if parent == self.root:
                break
            if parent.is_symlink():
                return False
        try:
            mode = file.lstat().st_mode
        except FileNotFoundError:
            return entry is None
        except NotADirectoryError:
            return False
        if (entry is None or entry[0] != b"100644" or
                not stat.S_ISREG(mode) or mode & 0o111):
            return False
        return file.read_bytes() == self.run("cat-file", "blob", entry[1].decode())

    def _reconcile_checkout_index(self, base: str, commit: str):
        """Recognize exact checkout results without replacing owner-staged work."""
        raw = self.run("diff-tree", "--no-commit-id", "--raw", "--no-abbrev",
                       "--no-renames", "-r", "-z", base, commit).split(b"\0")
        changed = {}
        for offset in range(0, len(raw) - 1, 2):
            old_mode, new_mode, old_oid, new_oid, _ = raw[offset].split()
            old_mode = old_mode[1:]  # The raw diff header starts with ':'.
            changed[raw[offset + 1]] = (
                (old_mode, old_oid) if old_mode != b"000000" else None,
                (new_mode, new_oid) if new_mode != b"000000" else None)
        if not changed:
            return
        index = Path(self.run("rev-parse", "--path-format=absolute", "--git-path", "index")
                     .decode().strip())
        lock = Path(str(index) + ".lock")
        try:
            descriptor = os.open(lock, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o666)
        except FileExistsError as error:
            raise Conflict("Git index is locked; the existing lock was preserved") from error
        lock_identity = os.fstat(descriptor)
        locked, temporary = True, None
        try:
            with os.fdopen(descriptor, "wb") as handle:
                entries = {}
                for item in self.run("ls-files", "--stage", "-z").split(b"\0"):
                    if not item:
                        continue
                    header, path = item.split(b"\t", 1)
                    if path not in changed:
                        continue
                    mode, oid, stage = header.split()
                    if stage != b"0":
                        raise Conflict("A checkout path has unresolved staged entries")
                    entries[path] = (mode, oid)
                updates = []
                for path, (before, after) in changed.items():
                    staged = entries.get(path)
                    name = path.decode("utf-8")
                    if staged != before and staged != after:
                        raise Conflict(f"A checkout path has unrelated staged changes: {name}")
                    if self._working_matches(name, after):
                        if staged != after:
                            updates.append((name, after))
                    elif staged == after or not self._working_matches(name, before):
                        raise Conflict(f"A checkout path has external changes: {name}")
                if not updates:
                    return
                fd, temporary = private_files.make_temporary_file(index.parent, prefix="checkout-index-")
                os.close(fd)
                env = {"GIT_INDEX_FILE": temporary}
                if index.exists():
                    shutil.copyfile(index, temporary)
                else:
                    Path(temporary).unlink()
                    self.run("read-tree", "--empty", env=env)
                for path, entry in updates:
                    if entry is None:
                        self.run("update-index", "--force-remove", "--", path, env=env)
                    else:
                        mode, oid = entry
                        self.run("update-index", "--add", "--cacheinfo",
                                 mode.decode(), oid.decode(), path, env=env)
                handle.write(Path(temporary).read_bytes())
                handle.flush()
                os.fsync(handle.fileno())
                os.replace(lock, index)
                locked = False
        finally:
            if temporary:
                Path(temporary).unlink(missing_ok=True)
            if locked:
                # A replacement after installation belongs to another Git user.
                try:
                    current = lock.lstat()
                except FileNotFoundError:
                    pass
                else:
                    if (current.st_dev, current.st_ino) == (lock_identity.st_dev, lock_identity.st_ino):
                        lock.unlink()

    def recorded_at(self, revision: str) -> str:
        seconds = int(self.run("show", "-s", "--format=%ct", revision).strip())
        return datetime.fromtimestamp(seconds, timezone.utc).isoformat().replace("+00:00", "Z")


def config_version(content) -> int:
    """The format of one exact ``graph/config.json``: a supported integer version with the published-ref configuration."""
    try:
        config = json.loads(content)
    except (TypeError, ValueError) as error:
        raise ContextError(f"Missing or invalid record: {CONFIG_PATH}") from error
    version = config.get("format_version") if isinstance(config, dict) else None
    if type(version) is not int or version not in READABLE_VERSIONS:
        raise ContextError(f"Unsupported context format version {version!r}; "
                           f"this engine reads formats {LEGACY_VERSION} and {FORMAT_VERSION} only")
    expected = {"format_version": version, "published_ref": PUBLIC_REF}
    if "personal_context_node" in config:
        expected["personal_context_node"] = identifier(config["personal_context_node"])
    if config != expected:
        raise ContextError(f"Context repository configuration is not the supported format {version} configuration")
    return version


class Snapshot:
    """An immutable published view, including evidence and source/object history.

    ``format_version`` is the published configuration's own format (2 or 3). Each event must carry the format of
    the configuration in the commit that published it, and the format never decreases along the history.
    """

    def __init__(self, git: Git, revision: str):
        self.git, self.revision = git, revision
        self.files = git.files(revision)
        if CONFIG_PATH not in self.files:
            raise ContextError(f"Missing or invalid record: {CONFIG_PATH}")
        self.format_version = config_version(self.files[CONFIG_PATH])
        self.personal_context_node = self._json(CONFIG_PATH).get("personal_context_node")
        self.nodes, self.edges, self.notes = {}, {}, {}
        for path, content in self.files.items():
            for prefix, target in (("graph/nodes/", self.nodes), ("graph/edges/", self.edges),
                                   ("notes/", self.notes)):
                if path.startswith(prefix):
                    record = json.loads(content)
                    if path != prefix + record["id"] + ".json":
                        raise ContextError("Object ID does not match its path")
                    if target is self.notes:
                        note_record(record)
                    target[record["id"]] = record
        self.catalogs = {kind: self._json(f"graph/catalogs/{kind}s.json")
                         for kind in ("node", "edge")}
        if self.format_version == LEGACY_VERSION and self.notes:
            raise ContextError(f"A format {LEGACY_VERSION} context cannot hold notes")
        self.event_commits = git.event_commits(revision)
        configs = git.blobs_at(self.event_commits.values(), CONFIG_PATH)
        # Each event as the commit that published it holds it: one Git call for all of them, not one per event.
        originals = git.at([(commit, f"graph/events/{event_id}.json") for event_id, commit in self.event_commits.items()])
        floor = LEGACY_VERSION
        self.events, self.by_commit = {}, {}
        self.sources, self.support, self.used_ids = {}, {}, set()
        self.actions, self.known_objects = {}, set()
        for event_id, commit in self.event_commits.items():
            path = f"graph/events/{event_id}.json"
            if path not in self.files:
                raise ContextError("A published immutable event is missing")
            event = self._json(path)
            if event["id"] != event_id:
                raise ContextError("Event identity does not match its path")
            version = config_version(configs[commit])
            if type(event.get("format_version")) is not int or event["format_version"] != version:
                raise ContextError(f"A published event is not format {version}")
            if version < floor:
                raise ContextError("The context format decreased along the published history")
            floor = version
            if event.get("input_mode") not in INPUT_MODES:
                raise ContextError("A published event has no supported input mode")
            original = originals[(commit, path)]
            if original is None:
                raise ContextError("A published event is not in the commit that published it")
            if original != self.files[path]:
                raise ContextError("An immutable event was modified")
            if version == LEGACY_VERSION and controlled.is_supervised(event):
                raise ContextError(f"A format {LEGACY_VERSION} event cannot be a supervised edit")
            controlled.check_event(event, self.files)
            controlled.check_commit(event, self.files.get(event["source"]["path"]),
                                    lambda paths, commit=commit: git.read(commit, paths))
            self.events[event_id], self.by_commit[commit] = event, event
            self.used_ids.add(event_id)
            self.used_ids.add(event["source"]["id"])
            self.sources[event["source"]["id"]] = event
            if event["input_mode"] == ACTION:
                self.actions[event["action"]["action_ref"]] = event
            for change in event["changes"]:
                if change["kind"] not in (RECORD_KINDS if version == FORMAT_VERSION else GRAPH_KINDS):
                    raise ContextError("A published event records an unsupported change kind")
                self.used_ids.add(change["id"])
                key = (change["kind"], change["id"])
                self.known_objects.add(key)
                self.support[key] = self.resolve_refs(change["support_after"], commit)
        if self.format_version < floor:
            raise ContextError("The context format decreased along the published history")
        if self.personal_context_node is not None:
            person = self.nodes.get(self.personal_context_node)
            if (person is None or ("node", self.personal_context_node) not in self.known_objects
                    or "person" not in person.get("attributes", {}).get("basic_entity_type", [])):
                raise ContextError("The canonical personal context node must be a published person")
        for note in self.notes.values():
            for link in note["objects"]:
                if (link["kind"], link["id"]) not in self.known_objects:
                    raise ContextError("A note links to a record that was never published")

    def _json(self, path):
        try:
            return json.loads(self.files[path])
        except (KeyError, ValueError) as error:
            raise ContextError(f"Missing or invalid record: {path}") from error

    @staticmethod
    def resolve_refs(refs, commit):
        return [commit if ref == "self" else ref for ref in refs]

    def objects(self, kind):
        """Graph objects only: notes are a separate collection (``records``/``notes``), never traversed."""
        if kind not in GRAPH_KINDS:
            raise ContextError("Object kind must be node or edge")
        return self.nodes if kind == "node" else self.edges

    def records(self, kind):
        """Every current record of one kind: node, edge, or note."""
        if kind not in RECORD_KINDS:
            raise ContextError("Record kind must be node, edge, or note")
        return self.notes if kind == "note" else self.objects(kind)

    def read(self, kind, object_id):
        try:
            record = self.records(kind)[object_id]
        except KeyError as error:
            raise ContextError(f"No current {kind} with ID {object_id}") from error
        result = {"record": json.loads(json.dumps(record)),
                  "support": list(self.support.get((kind, object_id), [])),
                  "revision": self.revision}
        if kind == "note":
            result["links"] = [{**link, "status": "current" if link["id"] in self.objects(link["kind"]) else "removed"}
                               for link in record["objects"]]
        return result

    def linked_notes(self, kind, object_id, *, offset=0, limit=20):
        """Current notes linking one current or historical node/edge, in note ID order, with their support."""
        from .input_modes import collection_page
        self.objects(kind)
        identifier(object_id)
        if (kind, object_id) not in self.known_objects:
            raise ContextError("No object of this kind/ID in published history")
        notes = [self.read("note", key) for key, note in sorted(self.notes.items())
                 if any(link["kind"] == kind and link["id"] == object_id for link in note["objects"])]
        return {"revision": self.revision, "kind": kind, "id": object_id,
                "current": object_id in self.objects(kind), **collection_page(notes, offset, limit)}

    def source_change(self, commit):
        if commit not in self.by_commit:
            raise ContextError("Citation does not identify a published source event")
        event = self.by_commit[commit]
        path = event["source"]["path"]
        before = self.git.files(event["base_revision"]).get(path)
        after = self.git.files(commit).get(path)
        return {"commit": commit, "input_mode": self.input_mode(event),
                "event": self.event(event["id"]), "before": before, "after": after}

    @staticmethod
    def input_mode(event):
        return event["input_mode"]

    def event(self, event_id):
        if event_id not in self.events:
            raise ContextError("No published event with this ID")
        event = json.loads(json.dumps(self.events[event_id]))
        commit = self.event_commits[event_id]
        for change in event["changes"]:
            for field in ("citations", "support_after"):
                change[field] = self.resolve_refs(change[field], commit)
            for development in change["developments"]:
                development["citations"] = self.resolve_refs(development["citations"], commit)
        if "action_associations" in event:
            for item in event["action_associations"]["associations"]:
                item["citations"] = self.resolve_refs(item["citations"], commit)
        return {**event, "input_mode": self.input_mode(event),
                "commit": commit, "recorded_at": self.git.recorded_at(commit)}

    def history(self, object_id, *, kind=None):
        result = []
        for event_id, event in self.events.items():
            commit = self.event_commits[event_id]
            if kind == "source" and event["source"]["id"] == object_id:
                result.append({"event_id": event_id, "commit": commit,
                               "input_mode": self.input_mode(event),
                               "recorded_at": self.git.recorded_at(commit),
                               "operation": event["operation"], "source": event["source"],
                               **{key: event[key] for key in ("record_context", "execution") if key in event}})
                continue
            for change in event["changes"]:
                if change["id"] != object_id or (kind and change["kind"] != kind):
                    continue
                resolved = json.loads(json.dumps(change))
                for field in ("citations", "support_after"):
                    resolved[field] = self.resolve_refs(resolved[field], commit)
                for development in resolved["developments"]:
                    development["citations"] = self.resolve_refs(development["citations"], commit)
                path = record_path(change["kind"], object_id)
                before = self.git.files(event["base_revision"]).get(path)
                after = self.git.files(commit).get(path)
                result.append({"event_id": event_id, "commit": commit,
                               "input_mode": self.input_mode(event),
                               "record_before": json.loads(before) if before else None,
                               "record_after": json.loads(after) if after else None,
                               "recorded_at": self.git.recorded_at(commit), **resolved})
        return result

    def neighbors(self, node_id: str, direction: str = "both"):
        if node_id not in self.nodes or direction not in ("in", "out", "both"):
            raise ContextError("Expected an existing node and direction in/out/both")
        edges = [edge for edge in self.edges.values()
                 if ((direction in ("out", "both") and edge["from_id"] == node_id) or
                     (direction in ("in", "both") and edge["to_id"] == node_id))]
        ids = {e[key] for e in edges for key in ("from_id", "to_id")} - {node_id}
        return {"nodes": [self.nodes[key] for key in sorted(ids)],
                "edges": sorted(edges, key=lambda e: e["id"]), "revision": self.revision}

    def supported_by(self, source_id: str):
        """Objects to reassess when a source changes, including support-only links."""
        if source_id not in self.sources:
            raise ContextError("No source with this ID")
        result = []
        for kind, objects in (("node", self.nodes), ("edge", self.edges), ("note", self.notes)):
            for object_id in objects:
                refs = self.support.get((kind, object_id), [])
                if any(self.by_commit[ref]["source"]["id"] == source_id for ref in refs):
                    result.append({"kind": kind, "id": object_id, **self.read(kind, object_id)})
        return sorted(result, key=lambda value: (value["kind"], value["id"]))

    def _note_metadata(self, event):
        commit = self.event_commits[event["id"]]
        return {"event_id": event["id"], "source": event["source"],
                "operation": event["operation"], "input_mode": event["input_mode"],
                "previous_source_event": event["previous_source_event"],
                "commit": commit, "recorded_at": self.git.recorded_at(commit),
                "disposition": event["handoff_note"]["disposition"],
                "text_bytes": len(event["handoff_note"]["text"].encode("utf-8"))}

    def handoff_notes(self, *, include_empty=False, offset=0, limit=20):
        from .input_modes import collection_page
        items = [self._note_metadata(event) for event in self.events.values()
                 if "handoff_note" in event and
                 (include_empty or event["handoff_note"]["disposition"] == "prepared")]
        return {"revision": self.revision, **collection_page(items, offset, limit)}

    def handoff_note(self, event_id, *, offset=0, limit=16000):
        event = self.events.get(event_id)
        if not event or "handoff_note" not in event:
            raise ContextError("No committed handoff note disposition for this event")
        if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 64000:
            raise ContextError("Text offset must be nonnegative and limit between 1 and 64000")
        content = event["handoff_note"]["text"]
        selected = content[offset:offset + limit]
        more = offset + len(selected) < len(content)
        return {"revision": self.revision, **self._note_metadata(event),
                "text": selected, "offset": offset, "total_characters": len(content),
                "has_more": more, "truncated": offset > 0 or more,
                "next_offset": offset + len(selected) if more else None}

    def action_events(self, action_ref):
        return [event for event in self.events.values()
                if event.get("action", {}).get("action_ref") == action_ref]

    def _action_revision(self, event):
        resolved = self.event(event["id"])
        # Read the original accepted text once from its deterministic evidence envelope.
        content = self.git.files(resolved["commit"]).get(event["source"]["path"])
        return ({key: resolved[key] for key in (
            "id", "input_mode", "operation", "source", "action", "action_associations",
            "association_transition", "previous_source_event", "commit", "recorded_at")}
            | ({"record_context": resolved["record_context"]} if "record_context" in resolved else {})
            | {"text": json.loads(content)["text"] if content is not None else None,
               "withdrawn": event["operation"] == "remove"})

    def action(self, action_ref, *, audit=False, offset=0, limit=20):
        from .input_modes import collection_page, opaque_ref
        opaque_ref(action_ref, "action_ref")
        if action_ref not in self.actions:
            raise ContextError("No accepted action with this reference at the selected revision")
        if audit:
            events = self.action_events(action_ref)
            result = collection_page(events, offset, limit)
            result["items"] = [self._action_revision(event) for event in result["items"]]
            return {"revision": self.revision, **result}
        return {"revision": self.revision, **self._action_revision(self.actions[action_ref])}

    def actions_history(self, *, tag_id=None, global_only=False, audit=False, offset=0, limit=20):
        """Published Action revisions, including those without graph associations."""
        from .input_modes import collection_page, opaque_ref
        if tag_id is not None:
            opaque_ref(tag_id, "tag_id")
        if type(global_only) is not bool or type(audit) is not bool:
            raise ContextError("global_only and audit must be booleans")
        events = []
        for event in self.events.values():
            if "action" not in event:
                continue
            action = event["action"]
            if not audit and (event["operation"] == "remove" or
                              self.actions[action["action_ref"]]["id"] != event["id"]):
                continue
            tags = action["tags"]
            if tag_id is not None and not any(tag["id"] == tag_id for tag in tags):
                continue
            if global_only and any(tag["project_id"] is not None for tag in tags):
                continue
            events.append(event)
        result = collection_page(events, offset, limit)
        result["items"] = [self._action_revision(event) for event in result["items"]]
        return {"revision": self.revision, "tag_id": tag_id, "global_only": global_only,
                "audit": audit, **result}

    def action_timeline(self, kind, object_id, *, audit=False, offset=0, limit=20):
        from .input_modes import collection_page
        self.objects(kind)
        identifier(object_id)
        if (kind, object_id) not in self.known_objects:
            raise ContextError("No object of this kind/ID in published history")
        relevant, events = set(), []
        for event in self.events.values():
            if "action" not in event:
                continue
            ref = event["action"]["action_ref"]
            associated = any(item["kind"] == kind and item["id"] == object_id
                             for item in event["action_associations"]["associations"])
            if associated:
                relevant.add(ref)
            if (audit and ref in relevant) or (not audit and associated and self.actions[ref]["id"] == event["id"]):
                events.append(event)
        result = collection_page(events, offset, limit)
        result["items"] = [self._action_revision(event) for event in result["items"]]
        return {"revision": self.revision, "kind": kind, "id": object_id, "audit": audit, **result}
