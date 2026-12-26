from __future__ import annotations

from collections import OrderedDict
from copy import deepcopy
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import threading

from qorqut_system import platform, private_files

from . import controlled
from .input_modes import ACTION, GENERAL, collection_page, opaque_ref, text_page
from .schema import (FULL_HASH, GRAPH_KINDS, RECORD_KINDS, Conflict, ContextError, ensure, identifier, link_states,
                     links_to, matches, note_record, pick, record_path, refuse)

PUBLIC_REF = "refs/heads/main"
FORMAT_VERSION = 3
LEGACY_VERSION = 2
READABLE_VERSIONS = (LEGACY_VERSION, FORMAT_VERSION)
CONFIG_PATH = "graph/config.json"
CURRENT_CONFIG = {"format_version": FORMAT_VERSION, "published_ref": PUBLIC_REF}
KEPT_BYTES = 64 * 1024 * 1024


class _Kept:
    """Least recently used immutable values under Git object IDs, which name the same thing in every repository."""

    def __init__(self, limit: int = KEPT_BYTES):
        self.limit = limit
        self._guard = threading.Lock()
        self.clear()

    def get(self, key, missing=None):
        with self._guard:
            if key not in self._items:
                return missing
            self._items.move_to_end(key)
            return self._items[key][0]

    def put(self, key, value, size: int) -> None:
        """``size`` is in bytes; a value above the limit is not kept."""
        size += 64
        with self._guard:
            self._size -= self._items.pop(key, (None, 0))[1]
            if size <= self.limit:
                self._items[key] = value, size
                self._size += size
            while self._size > self.limit:
                self._size -= self._items.popitem(last=False)[1][1]

    def clear(self) -> None:
        with self._guard:
            self._items, self._size = OrderedDict(), 0


KEPT = _Kept()
_ABSENT = object()
_GLOBAL_CONFIGS = ("/etc/gitconfig",)


def full_id(revision):
    return matches(FULL_HASH, revision)


def _identity(found):
    return found.st_dev, found.st_ino, found.st_mode, private_files.owner_of(found)


def _content_key(path, inspect=os.lstat):
    try:
        found = inspect(path)
    except FileNotFoundError:
        return None
    return *_identity(found), found.st_size, found.st_mtime_ns


def _read_if_present(path):
    try:
        return Path(path).read_bytes()
    except FileNotFoundError:
        return None


def published_ref_signature(root) -> tuple | None:
    """Equal for two calls only when Git would name the same published commit for ``root`` at both.

    ``None`` is a layout this cannot vouch for without Git: a ``.git`` file or linked worktree, reftable refs, a
    symbolic branch, a configuration include, or anything unreadable.
    """
    root = Path(root)
    git = root / ".git"
    try:
        top, directory = os.lstat(root), os.lstat(git)
        if not stat.S_ISDIR(directory.st_mode) or any(os.path.lexists(git / name) for name in ("commondir", "reftable")):
            return None
        branch = _read_if_present(git / PUBLIC_REF)
        home = os.environ.get("HOME", "")
        shared = os.environ.get("XDG_CONFIG_HOME") or (home and os.path.join(home, ".config"))
        configs = tuple(_read_if_present(path) for path in (
            git / "config", git / "config.worktree", *_GLOBAL_CONFIGS, home and os.path.join(home, ".gitconfig"),
            shared and os.path.join(shared, "git", "config")) if path)
        if (branch or b"").startswith(b"ref:") or any(b"include" in (config or b"").lower() for config in configs):
            return None
        executable = shutil.which("git")
        return (_identity(top), _identity(directory), _content_key(git / "HEAD"), branch,
                _content_key(git / "packed-refs"), configs, executable,
                executable and _content_key(executable, os.stat))
    except OSError:
        return None


class Git:
    def __init__(self, root: Path, *, private: bool = False):
        """``private`` makes what this Git creates owner-only, whatever the umask of the process."""
        self.root = root
        self._child = {"umask": 0o077} if private and platform.family() != "windows" else {}

    def _call(self, args, output, data, env, check=True):
        result = subprocess.run(
            ["git", "-C", str(self.root), "-c", "core.autocrlf=false", "-c", "core.attributesFile=/dev/null",
             "-c", "core.hooksPath=/dev/null", "-c", "user.name=Qorqut Context",
             "-c", "user.email=context@qorqut.invalid", *args],
            input=data, stdout=output, stderr=subprocess.PIPE,
            env={**{name: value for name, value in os.environ.items() if not name.startswith("GIT_")}, **(env or {})},
            **self._child)
        if check and result.returncode:
            raise ContextError(f"Git {args[0]} failed: {result.stderr.decode(errors='replace').strip()}")
        return result.stdout

    def run(self, *args, data: bytes | None = None, env: dict | None = None, check: bool = True) -> bytes:
        return self._call(args, subprocess.PIPE, data, env, check)

    def stream(self, *args, output, data: bytes | None = None, env: dict | None = None) -> None:
        self._call(args, output, data, env)

    def _line(self, *args, **options):
        return self.run(*args, **options).decode().strip()

    def head(self) -> str:
        return self._line("rev-parse", "--verify", PUBLIC_REF)

    def common_directory(self) -> Path:
        return Path(self._line("rev-parse", "--path-format=absolute", "--git-common-dir")).resolve()

    def resolve(self, revision: str | None = None) -> str:
        """The full ID of a commit in the published history."""
        head = self.head()
        revision = revision or head
        ensure(isinstance(revision, str), "revision must be a Git revision string")
        commit = self._line("rev-parse", "--verify", "--end-of-options", revision + "^{commit}")
        self.run("merge-base", "--is-ancestor", commit, head)
        return commit

    def _rows(self, name, revision, read):
        """The pairs that ``read()`` gives; kept when ``revision`` is a full commit ID."""
        rows = KEPT.get((name, revision)) if full_id(revision) else None
        if rows is None:
            rows = tuple(read())
            if full_id(revision):
                KEPT.put((name, revision), rows, sum(len(first) + len(second) + 140 for first, second in rows))
        return rows

    def _tree(self, revision, *paths):
        for entry in self.run("ls-tree", "-r", "-z", revision, *(("--", *paths) if paths else ())).split(b"\0"):
            if entry:
                header, path = entry.split(b"\t", 1)
                mode, kind, oid = header.split()
                ensure((mode, kind) == (b"100644", b"blob"),
                       "Context snapshots may contain only regular non-executable files")
                yield path.decode(), oid

    def files(self, revision: str) -> dict[str, bytes]:
        return self._blobs(self._rows("files", revision, lambda: self._tree(revision)))

    def read(self, revision: str, paths) -> dict[str, bytes | None]:
        located = {path: KEPT.get(("path", revision, path), _ABSENT) for path in sorted(set(paths))}
        asked = [path for path, oid in located.items() if oid is _ABSENT]
        if asked:
            found = dict(self._tree(revision, *asked))
            for path in asked:
                located[path] = found.get(path)
                if full_id(revision):
                    KEPT.put(("path", revision, path), located[path], len(path) + 160)
        contents = self._blobs([(path, oid) for path, oid in located.items() if oid])
        return {path: contents.get(path) for path in located}

    def blobs_at(self, commits, path: str) -> dict[str, bytes | None]:
        return {commit: content for (commit, _), content in self.at((commit, path) for commit in commits).items()}

    def at(self, pairs) -> dict[tuple[str, str], bytes | None]:
        result = {pair: KEPT.get(("at", *pair), _ABSENT) for pair in sorted(set(pairs))}
        asked = [pair for pair, content in result.items() if content is _ABSENT]
        ensure(not any("\n" in name for pair in asked for name in pair),
               "A Git revision or path cannot contain a line break")
        for pair, (_, content) in zip(asked, self._batch([":".join(pair).encode() for pair in asked])):
            result[pair] = content
            # Nothing found is not kept: the commit itself may be missing and arrive later.
            if content is not None and full_id(pair[0]):
                KEPT.put(("at", *pair), content, len(pair[1]) + len(content) + 120)
        return result

    def _batch(self, names):
        """``(type, content)`` of each named object, ``(None, None)`` where it is missing."""
        if not names:
            return []
        output, offset, result = self.run("cat-file", "--batch", data=b"\n".join([*names, b""])), 0, []
        for _ in names:
            start = output.index(b"\n", offset) + 1
            header = output[offset:start].split()
            if header[-1] == b"missing":
                result.append((None, None))
                offset = start
            else:
                end = start + int(header[2])
                result.append((header[1], output[start:end]))
                offset = end + 1
        return result

    def _blobs(self, entries):
        contents = {oid: KEPT.get(("blob", oid)) for _, oid in entries}
        asked = [oid for oid, content in contents.items() if content is None]
        for oid, (kind, content) in zip(asked, self._batch(asked)):
            ensure(kind == b"blob", "Expected a Git blob")
            contents[oid] = content
            KEPT.put(("blob", oid), content, len(content) + 120)
        return {path: contents[oid] for path, oid in entries}

    def event_commits(self, revision: str) -> dict[str, str]:
        def read():
            commit, found = None, {}
            for line in self.run("log", "--reverse", "--format=COMMIT:%H", "--name-only", "--diff-filter=A", revision,
                                 "--", "graph/events/").decode().splitlines():
                if line.startswith("COMMIT:"):
                    commit = line.removeprefix("COMMIT:")
                elif line.startswith("graph/events/"):
                    ensure(Path(line).stem not in found, "An immutable event ID was reintroduced")
                    found[Path(line).stem] = commit
            return found.items()
        return dict(self._rows("events", revision, read))

    def require_clean(self):
        ensure(not self.run("status", "--porcelain", "--untracked-files=all", "--ignored").strip(),
               "The context checkout has external edits; preserve and resolve them first", Conflict)

    def _update_index(self, env, path, entry):
        self.run("update-index", *(("--add", "--cacheinfo", *entry, path) if entry else ("--force-remove", "--", path)),
                 env=env)

    def commit(self, files: dict[str, bytes | None], runtime: Path, base: str | None, message: str) -> str:
        """An unpublished commit on ``base`` with the given files changed, ``None`` removing one."""
        handle, index = private_files.make_temporary_file(runtime, prefix="git-index-")
        os.close(handle)
        os.unlink(index)  # Git takes a valid index or no file, never an empty one.
        env = {"GIT_INDEX_FILE": index}
        try:
            self.run("read-tree", base or "--empty", env=env)
            for path, content in sorted(files.items()):
                self._update_index(env, path, None if content is None else (
                    "100644", self._line("hash-object", "-w", "--stdin", data=content)))
            tree = self._line("write-tree", env=env)
            return self._line("commit-tree", tree, *(("-p", base) if base else ()), data=f"{message}\n".encode())
        finally:
            for name in (index, index + ".lock"):
                Path(name).unlink(missing_ok=True)

    def publish(self, commit: str, base: str | None):
        with refuse(ContextError, "Publication base changed; the draft has been retained", Conflict):
            self.run("update-ref", PUBLIC_REF, commit, base or "0" * len(commit))

    def checkout(self, base: str | None, commit: str):
        """Bring index and working files from ``base`` to ``commit``; external changes to them are refused."""
        if base:
            self._reconcile_index(base, commit)
        self.run("read-tree", "-m", "-u", base or self._line("mktree", data=b""), commit)

    def _holds(self, path, entry):
        file = self.root / path
        if any(parent.is_symlink() for parent in file.parents if parent.is_relative_to(self.root) and parent != self.root):
            return False
        try:
            mode = file.lstat().st_mode
        except FileNotFoundError:
            return entry is None
        except NotADirectoryError:
            return False
        return (entry is not None and entry[0] == "100644" and stat.S_ISREG(mode) and not mode & 0o111
                and file.read_bytes() == self.run("cat-file", "blob", entry[1]))

    def _changed_entries(self, base, commit):
        fields = os.fsdecode(self.run("diff-tree", "--no-commit-id", "--raw", "--no-abbrev", "--no-renames", "-r",
                                      "-z", base, commit)).split("\0")
        result = {}
        for header, path in zip(fields[::2], fields[1::2]):
            old_mode, new_mode, old, new, _ = header.removeprefix(":").split()
            result[path] = tuple(None if mode == "000000" else (mode, oid)
                                 for mode, oid in ((old_mode, old), (new_mode, new)))
        return result

    def _reconcile_index(self, base, commit):
        """Stage paths whose working file is already as in ``commit``, as an interrupted checkout leaves them."""
        changed = self._changed_entries(base, commit)
        if not changed:
            return
        index = Path(self._line("rev-parse", "--path-format=absolute", "--git-path", "index"))
        lock = Path(f"{index}.lock")
        with refuse(FileExistsError, "Git index is locked; the existing lock was preserved", Conflict):
            handle = os.fdopen(os.open(lock, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o666),
                               "wb")
        held, temporary = os.fstat(handle.fileno()), None
        try:
            with handle:
                staged = {}
                for item in os.fsdecode(self.run("ls-files", "--stage", "-z")).split("\0"):
                    header, _, path = item.partition("\t")
                    if path in changed:
                        mode, oid, stage = header.split()
                        ensure(stage == "0", "A checkout path has unresolved staged entries", Conflict)
                        staged[path] = mode, oid
                updates = {}
                for path, (before, after) in changed.items():
                    entry = staged.get(path)
                    ensure(entry in (before, after), f"A checkout path has unrelated staged changes: {path}", Conflict)
                    if not self._holds(path, after):
                        ensure(entry != after and self._holds(path, before),
                               f"A checkout path has external changes: {path}", Conflict)
                    elif entry != after:
                        updates[path] = after
                if not updates:
                    return
                descriptor, temporary = private_files.make_temporary_file(index.parent, prefix="checkout-index-")
                os.close(descriptor)
                env = {"GIT_INDEX_FILE": temporary}
                if index.exists():
                    shutil.copyfile(index, temporary)
                else:
                    os.unlink(temporary)
                    self.run("read-tree", "--empty", env=env)
                for path, entry in updates.items():
                    self._update_index(env, path, entry)
                handle.write(Path(temporary).read_bytes())
                handle.flush()
                os.fsync(handle.fileno())
                os.replace(lock, index)
        finally:
            if temporary:
                Path(temporary).unlink(missing_ok=True)
            # Once installed as the index, a lock at this path is another Git user's.
            try:
                if os.path.samestat(lock.lstat(), held):
                    lock.unlink()
            except FileNotFoundError:
                pass

    def recorded_at(self, revision: str) -> str:
        seconds = int(self.run("show", "-s", "--format=%ct", revision))
        return datetime.fromtimestamp(seconds, timezone.utc).isoformat().replace("+00:00", "Z")


def _record(files, path):
    with refuse((KeyError, TypeError, ValueError), f"Missing or invalid record: {path}"):
        return json.loads(files[path])


def config_version(content) -> int:
    config = _record({CONFIG_PATH: content}, CONFIG_PATH)
    version = config.get("format_version") if isinstance(config, dict) else None
    ensure(type(version) is int and version in READABLE_VERSIONS,
           f"Unsupported context format version {version!r}; "
           f"this engine reads formats {LEGACY_VERSION} and {FORMAT_VERSION} only")
    expected = {"format_version": version, "published_ref": PUBLIC_REF}
    if "personal_context_node" in config:
        expected["personal_context_node"] = identifier(config["personal_context_node"])
    ensure(config == expected,
           f"Context repository configuration is not the supported format {version} configuration")
    return version


class Snapshot:
    """The checked immutable view of one published commit; readers share it and must not change its records."""

    def __init__(self, git: Git, revision: str):
        self.git, self.revision, self.files = git, revision, git.files(revision)
        self.format_version = config_version(self.files.get(CONFIG_PATH))
        self.personal_context_node = _record(self.files, CONFIG_PATH).get("personal_context_node")
        self.nodes, self.edges, self.notes = {}, {}, {}
        folders = {"graph/nodes/": self.nodes, "graph/edges/": self.edges, "notes/": self.notes}
        for path, content in self.files.items():
            for folder, records in folders.items():
                if path.startswith(folder):
                    record = json.loads(content)
                    ensure(path == f"{folder}{record['id']}.json", "Object ID does not match its path")
                    if records is self.notes:
                        note_record(record)
                    records[record["id"]] = record
        self.catalogs = {kind: _record(self.files, f"graph/catalogs/{kind}s.json") for kind in GRAPH_KINDS}
        ensure(self.format_version != LEGACY_VERSION or not self.notes,
               f"A format {LEGACY_VERSION} context cannot hold notes")
        self.event_commits = git.event_commits(revision)
        self.events, self.by_commit, self.sources, self.actions, self.support = {}, {}, {}, {}, {}
        self.used_ids, self.known_objects = set(), set()
        paths = {event_id: f"graph/events/{event_id}.json" for event_id in self.event_commits}
        configs = git.blobs_at(self.event_commits.values(), CONFIG_PATH)
        originals = git.at((commit, paths[event_id]) for event_id, commit in self.event_commits.items())
        floor = LEGACY_VERSION
        for event_id, commit in self.event_commits.items():
            floor = self._add_event(event_id, commit, configs[commit], originals[commit, paths[event_id]], floor)
        ensure(self.format_version >= floor, "The context format decreased along the published history")
        owner = self.personal_context_node
        ensure(owner is None or ("node", owner) in self.known_objects and "person" in self.nodes.get(owner, {}).get(
            "attributes", {}).get("basic_entity_type", []),
               "The canonical personal context node must be a published person")
        ensure(all((link["kind"], link["id"]) in self.known_objects
                   for note in self.notes.values() for link in note["objects"]),
               "A note links to a record that was never published")

    def _add_event(self, event_id, commit, config, original, floor):
        """Check and index the next event of the history; returns the format that later events cannot go below."""
        path = f"graph/events/{event_id}.json"
        ensure(path in self.files, "A published immutable event is missing")
        event = _record(self.files, path)
        ensure(event["id"] == event_id, "Event identity does not match its path")
        version = config_version(config)
        ensure(type(event.get("format_version")) is int and event["format_version"] == version,
               f"A published event is not format {version}")
        ensure(version >= floor, "The context format decreased along the published history")
        ensure(event.get("input_mode") in (GENERAL, ACTION), "A published event has no supported input mode")
        ensure(original is not None, "A published event is not in the commit that published it")
        ensure(original == self.files[path], "An immutable event was modified")
        ensure(version != LEGACY_VERSION or controlled.route(event) is not controlled.SUPERVISED,
               f"A format {LEGACY_VERSION} event cannot be a supervised edit")
        controlled.check_event(event, self.files, lambda paths: self.git.read(commit, paths))
        self.events[event_id] = self.by_commit[commit] = self.sources[event["source"]["id"]] = event
        self.used_ids |= {event_id, event["source"]["id"]}
        if event["input_mode"] == ACTION:
            self.actions[event["action"]["action_ref"]] = event
        for change in event["changes"]:
            ensure(change["kind"] in (RECORD_KINDS if version == FORMAT_VERSION else GRAPH_KINDS),
                   "A published event records an unsupported change kind")
            key = change["kind"], change["id"]
            self.used_ids.add(change["id"])
            self.known_objects.add(key)
            self.support[key] = self.resolve_refs(change["support_after"], commit)
        return version

    @staticmethod
    def resolve_refs(refs, commit):
        return [commit if ref == "self" else ref for ref in refs]

    def _resolved(self, value, commit):
        if isinstance(value, list):
            return [self._resolved(member, commit) for member in value]
        if not isinstance(value, dict):
            return value
        return {name: self.resolve_refs(member, commit) if name in ("citations", "support_after")
                else self._resolved(member, commit) for name, member in value.items()}

    def objects(self, kind):
        ensure(kind in GRAPH_KINDS, "Object kind must be node or edge")
        return self.nodes if kind == "node" else self.edges

    def records(self, kind):
        ensure(kind in RECORD_KINDS, "Record kind must be node, edge, or note")
        return self.notes if kind == "note" else self.objects(kind)

    def _published(self, kind, object_id):
        self.objects(kind)
        ensure((kind, identifier(object_id)) in self.known_objects, "No object of this kind/ID in published history")

    def read(self, kind, object_id):
        with refuse(KeyError, f"No current {kind} with ID {object_id}"):
            record = self.records(kind)[object_id]
        return {"record": deepcopy(record), "support": list(self.support.get((kind, object_id), [])),
                "revision": self.revision,
                **({"links": link_states(record, {name: self.objects(name) for name in GRAPH_KINDS})}
                   if kind == "note" else {})}

    def linked_notes(self, kind, object_id, *, offset=0, limit=20):
        self._published(kind, object_id)
        notes = [self.read("note", key) for key, note in sorted(self.notes.items()) if links_to(note["objects"], kind, object_id)]
        return {"revision": self.revision, "kind": kind, "id": object_id, "current": object_id in self.objects(kind),
                **collection_page(notes, offset, limit)}

    def _versions(self, event, path):
        return [self.git.files(revision).get(path)
                for revision in (event["base_revision"], self.event_commits[event["id"]])]

    def source_change(self, commit):
        ensure(commit in self.by_commit, "Citation does not identify a published source event")
        event = self.by_commit[commit]
        before, after = self._versions(event, event["source"]["path"])
        return {"commit": commit, "input_mode": event["input_mode"], "event": self.event(event["id"]),
                "before": before, "after": after}

    @staticmethod
    def input_mode(event):
        return event["input_mode"]

    def event(self, event_id):
        ensure(event_id in self.events, "No published event with this ID")
        event, commit = deepcopy(self.events[event_id]), self.event_commits[event_id]
        event.update(self._resolved(pick(event, "changes", "action_associations"), commit))
        return {**event, "commit": commit, "recorded_at": self.git.recorded_at(commit)}

    def history(self, object_id, *, kind=None):
        result = []
        for event_id, event in self.events.items():
            commit = self.event_commits[event_id]
            head = {"event_id": event_id, "commit": commit, "input_mode": event["input_mode"]}
            if kind == "source" and event["source"]["id"] == object_id:
                result.append({**head, "recorded_at": self.git.recorded_at(commit), "operation": event["operation"],
                               "source": event["source"],
                               **pick(event, "record_context", "execution")})
                continue
            for change in event["changes"]:
                if change["id"] == object_id and kind in (None, "", change["kind"]):
                    before, after = self._versions(event, record_path(change["kind"], object_id))
                    result.append({**head, "record_before": before and json.loads(before),
                                   "record_after": after and json.loads(after),
                                   "recorded_at": self.git.recorded_at(commit), **self._resolved(change, commit)})
        return result

    def neighbors(self, node_id: str, direction: str = "both"):
        ensure(node_id in self.nodes and direction in ("in", "out", "both"),
               "Expected an existing node and direction in/out/both")
        ends = [end for way, end in (("out", "from_id"), ("in", "to_id")) if direction in (way, "both")]
        edges = sorted((edge for edge in self.edges.values() if node_id in [edge[end] for end in ends]),
                       key=lambda edge: edge["id"])
        ids = {edge[end] for edge in edges for end in ("from_id", "to_id")} - {node_id}
        return {"nodes": [self.nodes[key] for key in sorted(ids)], "edges": edges, "revision": self.revision}

    def supported_by(self, source_id: str):
        ensure(source_id in self.sources, "No source with this ID")
        return [{"kind": kind, "id": object_id, **self.read(kind, object_id)}
                for kind in sorted(RECORD_KINDS) for object_id in sorted(self.records(kind))
                if any(self.by_commit[ref]["source"]["id"] == source_id
                       for ref in self.support.get((kind, object_id), []))]

    def _note_metadata(self, event):
        commit, note = self.event_commits[event["id"]], event["handoff_note"]
        return {"event_id": event["id"],
                **pick(event, "source", "operation", "input_mode", "previous_source_event"),
                "commit": commit, "recorded_at": self.git.recorded_at(commit), "disposition": note["disposition"],
                "text_bytes": len(note["text"].encode())}

    def handoff_notes(self, *, include_empty=False, offset=0, limit=20):
        items = [self._note_metadata(event) for event in self.events.values() if "handoff_note" in event
                 and (include_empty or event["handoff_note"]["disposition"] == "prepared")]
        return {"revision": self.revision, **collection_page(items, offset, limit)}

    def handoff_note(self, event_id, *, offset=0, limit=16000):
        event = self.events.get(event_id, {})
        ensure("handoff_note" in event, "No committed handoff note disposition for this event")
        ensure(type(offset) is int and offset >= 0 and type(limit) is int and 1 <= limit <= 64000,
               "Text offset must be nonnegative and limit between 1 and 64000")
        return {"revision": self.revision, **self._note_metadata(event),
                **text_page(event["handoff_note"]["text"], offset, limit)}

    def action_events(self, action_ref):
        return [event for event in self.events.values() if event.get("action", {}).get("action_ref") == action_ref]

    def _action_revision(self, event):
        resolved = self.event(event["id"])
        content = self.git.files(resolved["commit"]).get(event["source"]["path"])
        return {**pick(resolved, "id", "input_mode", "operation", "source", "action", "action_associations",
                       "association_transition", "previous_source_event", "commit", "recorded_at", "record_context"),
                "text": None if content is None else json.loads(content)["text"],
                "withdrawn": event["operation"] == "remove"}

    def _action_page(self, events, offset, limit):
        result = collection_page(events, offset, limit)
        return {**result, "items": [self._action_revision(event) for event in result["items"]]}

    def _is_latest(self, event):
        return self.actions[event["action"]["action_ref"]] is event

    def action(self, action_ref, *, audit=False, offset=0, limit=20):
        opaque_ref(action_ref, "action_ref")
        ensure(action_ref in self.actions, "No accepted action with this reference at the selected revision")
        return {"revision": self.revision, **(
            self._action_page(self.action_events(action_ref), offset, limit) if audit
            else self._action_revision(self.actions[action_ref]))}

    def actions_history(self, *, tag_id=None, global_only=False, audit=False, offset=0, limit=20):
        if tag_id is not None:
            opaque_ref(tag_id, "tag_id")
        ensure(type(global_only) is bool and type(audit) is bool, "global_only and audit must be booleans")
        events = [event for event in self.events.values() if "action" in event
                  and (audit or event["operation"] != "remove" and self._is_latest(event))
                  and (tag_id is None or any(tag["id"] == tag_id for tag in event["action"]["tags"]))
                  and not (global_only and any(tag["project_id"] is not None for tag in event["action"]["tags"]))]
        return {"revision": self.revision, "tag_id": tag_id, "global_only": global_only, "audit": audit,
                **self._action_page(events, offset, limit)}

    def action_timeline(self, kind, object_id, *, audit=False, offset=0, limit=20):
        """The latest revisions associated with an object, or with ``audit`` every revision since the first such one."""
        self._published(kind, object_id)
        relevant, events = set(), []
        for event in self.events.values():
            if "action" not in event:
                continue
            associated = links_to(event["action_associations"]["associations"], kind, object_id)
            if associated:
                relevant.add(event["action"]["action_ref"])
            if event["action"]["action_ref"] in relevant if audit else associated and self._is_latest(event):
                events.append(event)
        return {"revision": self.revision, "kind": kind, "id": object_id, "audit": audit,
                **self._action_page(events, offset, limit)}
