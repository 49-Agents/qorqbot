import base64
from contextlib import contextmanager
import errno
import hashlib
import json
import os
from pathlib import Path
import re
import selectors
import stat
import subprocess
import time

import yaml

from qorqut import native_paths
from qorqut_system import private_files, processes, programs

MAX_FILE_BYTES = 16 * 1024 * 1024
MAX_GIT_OUTPUT_BYTES = 4 * 1024 * 1024
GIT_TIMEOUT_SECONDS = 15
_SKIPPED = {".git", ".venv", "venv", "node_modules", "__pycache__"}
_CREDENTIALS = {"credentials.json", "secrets.json"}
ROOT_RESOURCE_EXCLUDES = frozenset(_SKIPPED | _CREDENTIALS | {
    ".pytest_cache", ".cache", ".claude", ".agents", ".codex", ".credentials", "runtime", "sessions", "credentials", "secrets"})
_KEYS = (".pem", ".key", ".token")


class ImportFailure(ValueError):
    def __init__(self, code, message, **details):
        super().__init__(message)
        self.code, self.message, self.details = code, message, details


def private_resource(name):
    return name in ROOT_RESOURCE_EXCLUDES or name.startswith(".env") or name.endswith((*_KEYS, ".sqlite", ".sqlite3", ".db", ".log"))


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def digest(value):
    return hashlib.sha256(value if isinstance(value, bytes) else canonical(value)).hexdigest()


def without(value, *keys):
    return {key: item for key, item in value.items() if key not in keys}


def sealed(value, key):
    """Add under ``key`` the digest of everything else in ``value``."""
    value[key] = digest(value)
    return value


HEX = {size: re.compile(r"[0-9a-f]{%d}\Z" % size) for size in (32, 40, 64)}


def is_hex(value, size=64):
    return isinstance(value, str) and HEX[size].match(value) is not None


def is_instance_id(value):
    return isinstance(value, str) and value.startswith("inst_") and is_hex(value[5:], 32)


def encoded(value):
    return base64.b64encode(value).decode("ascii")


def decoded(value):
    try:
        return base64.b64decode(value, validate=True)
    except (ValueError, TypeError) as exc:
        raise ImportFailure("invalid_content", "Expected base64 file bytes") from exc


def unique(pairs, failure):
    """A JSON object of ``pairs``; ``failure(key)`` makes the exception for a repeated key."""
    result = {}
    for key, value in pairs:
        if key in result:
            raise failure(key)
        result[key] = value
    return result


def identifier(value):
    if isinstance(value, str) and re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,63}", value):
        return value
    raise ImportFailure("invalid_id", "Expected a lowercase package or entry ID", value=value)


def relative(value):
    parts = value.split("/") if isinstance(value, str) else [""]
    if "\\" in str(value) or "\0" in str(value) or {"", ".", "..", ".env", *_SKIPPED}.intersection(parts):
        raise ImportFailure("unsafe_path", "Expected a safe relative source path", path=value)
    if any(part.endswith(_KEYS) or part in _CREDENTIALS for part in parts):
        raise ImportFailure("unsafe_path", "Credential files are not source assets", path=value)
    return value


def crosses_link(path):
    return any(part.is_symlink() for part in (path, *path.parents))


def absolute(value):
    path = Path(value)
    code = "unsafe_path"
    if not path.is_absolute() or ".." in path.parts:
        message = "Source roots must be explicit absolute paths"
    elif crosses_link(path):
        message = "Symlink source roots are not allowed"
    elif path.is_dir():
        return path
    else:
        code, message = "missing_source", "Source root is not a directory"
    raise ImportFailure(code, message, path=str(path))


class UniqueLoader(yaml.SafeLoader):
    pass


def _mapping(loader, node, deep=False):
    result = {}
    for key, value in node.value:
        name = loader.construct_object(key, deep=deep)
        if name in result:
            raise ImportFailure("invalid_manifest", "Duplicate YAML key", key=str(name))
        result[name] = loader.construct_object(value, deep=deep)
    return result


UniqueLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _mapping)


def read_yaml(data):
    try:
        value = yaml.load(data.decode("utf-8"), Loader=UniqueLoader)
    except (yaml.YAMLError, UnicodeError) as exc:
        raise ImportFailure("invalid_manifest", "Invalid UTF-8 YAML", reason=str(exc)) from exc
    if isinstance(value, dict):
        return value
    raise ImportFailure("invalid_manifest", "Native manifest must be a mapping")


def git_executable():
    return (native_paths.executable("git") if native_paths.root()
            else native_paths.shipped("git") or programs.find("git"))


@contextmanager
def open_path(root, parts=()):
    """The open folder at the absolute path ``root`` and ``parts`` below it, no component of which may be a link."""
    folder = private_files.open_folder(root.anchor, follow_link=True)  # The anchor is the drive on Windows.
    try:
        for part in (*root.parts[1:], *parts):
            child = private_files.open_child_folder(folder, part)
            folder.close()
            folder = child
        yield folder
    finally:
        folder.close()


def signature(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def parents(path):
    """Every folder above ``path``, the outermost first."""
    return [path[:index] for index, letter in enumerate(path) if letter == "/"]


def is_count(value):
    return type(value) is int and value >= 0


def read_chunks(descriptor, limit, oversized):
    size = 0
    while chunk := os.read(descriptor, min(65536, limit - size + 1)):
        size += len(chunk)
        if size > limit:
            raise oversized
        yield chunk


def read_output(process, deadline, timed_out, oversized):
    """The process's stdout; it and a piped stderr share MAX_GIT_OUTPUT_BYTES and the monotonic ``deadline``."""
    chunks, total = [], 0
    with selectors.DefaultSelector() as selector:
        for pipe in filter(None, (process.stdout, process.stderr)):
            selector.register(pipe, selectors.EVENT_READ)
        while selector.get_map():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise timed_out
            for key, _ in selector.select(remaining):
                chunk = os.read(key.fd, min(65536, MAX_GIT_OUTPUT_BYTES - total + 1))
                if not chunk:
                    selector.unregister(key.fileobj)
                total += len(chunk)
                if total > MAX_GIT_OUTPUT_BYTES:
                    raise oversized
                if key.fileobj is process.stdout:
                    chunks.append(chunk)
    return b"".join(chunks)


class Source:
    """Reads one explicitly supplied root and never follows a link in it."""

    def __init__(self, source_id, root, owner, enabled, diagnostics, *, export_component=None, manifest_digest=None, installed_distribution=None):
        self.id, self.root = identifier(source_id), absolute(root)
        self.owner, self.enabled, self.diagnostics = owner, enabled, diagnostics
        self.export_component, self.manifest_digest = export_component, manifest_digest
        self.installed_distribution = installed_distribution
        self.used, self.classified = {}, set()
        self.commit = self.repo_prefix = self.clean = self._git_root = self._git_filters = None
        if installed_distribution is not None:
            return
        if export_component is not None:
            self.commit, self.repo_prefix = export_component["commit"], ""
            return
        self._git_root = next((folder for folder in (self.root, *self.root.parents) if (folder / ".git").exists()), None)
        try:
            self.commit = self.git("rev-parse", "HEAD").strip()
            self.repo_prefix = self.git("rev-parse", "--show-prefix").strip()
            self.clean = not self.git("status", "--porcelain", "--untracked-files=all", "--", ".").strip()
            if not self.clean:
                self.issue("dirty_source", "Source must be a clean committed snapshot")
        except (OSError, subprocess.CalledProcessError):
            optional = self.id.startswith("custom-") or self.id == "email-guidance"
            self.issue("unversioned_snapshot", "No Git commit; provenance uses the supplied snapshot digest",
                       severity="info" if optional else "error")

    def git(self, *args):
        if self._git_root is None:
            raise FileNotFoundError("No source Git repository")
        if self._git_filters is None:
            # Reading the configuration runs no filter; every later call overrides the drivers found here.
            found = self._git_run("config", "--null", "--name-only", "--get-regexp",
                                  r"^filter\..*\.(clean|smudge|process|required)$", allowed=(0, 1))
            self._git_filters = [
                (f"{driver}.{key}", "false" if key == "required" else "")
                for driver in sorted({name.rsplit(".", 1)[0] for name in found.split("\0") if name})
                for key in ("clean", "smudge", "process", "required")]
        return self._git_run(*args)

    def _git_run(self, *args, allowed=(0,)):
        executable = git_executable()
        if executable is None:
            raise FileNotFoundError("Git is unavailable")
        off = os.devnull
        filters = self._git_filters or []
        environment = {
            "PATH": programs.system_path(), "HOME": off, "XDG_CONFIG_HOME": off, "LC_ALL": "C",
            "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_SYSTEM": off, "GIT_CONFIG_GLOBAL": off, "GIT_ATTR_NOSYSTEM": "1",
            "GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0", "GIT_NO_REPLACE_OBJECTS": "1",
            "GIT_CONFIG_COUNT": str(len(filters))}
        for index, pair in enumerate(filters):
            environment[f"GIT_CONFIG_KEY_{index}"], environment[f"GIT_CONFIG_VALUE_{index}"] = pair
        command = [executable, "--no-pager"]
        for setting in (f"core.hooksPath={off}", "core.fsmonitor=false", f"core.attributesFile={off}", "diff.external="):
            command += ["-c", setting]
        command += ["-C", str(self.root), f"--work-tree={self._git_root}", *args]
        timed_out = ImportFailure("source_git_timeout", "Source Git inspection timed out")
        with processes.start_in_background(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                           env=native_paths.environment(environment)) as process:
            deadline = time.monotonic() + GIT_TIMEOUT_SECONDS
            try:
                output = read_output(process, deadline, timed_out,
                                     ImportFailure("source_git_output_limit", "Source Git output exceeds its limit"))
                try:
                    process.wait(timeout=max(0.001, deadline - time.monotonic()))
                except subprocess.TimeoutExpired as exc:
                    raise timed_out from exc
            except BaseException:
                try:
                    processes.kill_process_group(process.pid)
                except ProcessLookupError:
                    pass
                process.wait()
                raise
        if process.returncode not in allowed:
            raise subprocess.CalledProcessError(process.returncode, command)
        return output.decode("utf-8", "surrogateescape")

    def issue(self, code, message, path=None, severity="error", **extra):
        self.diagnostics.append(dict(code=code, message=message, source_id=self.id, path=path, severity=severity, **extra))

    @contextmanager
    def _directory(self, parts=()):
        try:
            with open_path(self.root, parts) as folder:
                yield folder
        except OSError as exc:
            if exc.errno in {errno.ELOOP, errno.ENOTDIR}:
                raise ImportFailure("unsafe_path", "Source directory is a symlink or not a directory") from exc
            raise

    def exists(self, rel):
        relative(rel)
        if self.installed_distribution is not None and not rel.startswith(f"qorqut_{self.id}/"):
            return False
        *folders, name = rel.split("/")
        try:
            with self._directory(folders) as parent:
                linked = stat.S_ISLNK(private_files.stat_entry(parent, name).st_mode)
        except FileNotFoundError:
            return False
        if linked:
            raise ImportFailure("unsafe_path", "Source symlinks are not allowed", path=rel)
        return True

    def read(self, rel):
        *folders, name = relative(rel).split("/")
        oversized = ImportFailure("oversized_resource", "Source file exceeds the byte limit", path=rel)
        try:
            with self._directory(folders) as parent:
                descriptor = private_files.open_read(parent, name, nonblock=True)
                try:
                    before = os.fstat(descriptor)
                    if not stat.S_ISREG(before.st_mode):
                        raise ImportFailure("unsafe_path", "Source asset is not a regular file", path=rel)
                    if before.st_size > MAX_FILE_BYTES:
                        raise oversized
                    data = b"".join(read_chunks(descriptor, MAX_FILE_BYTES, oversized))
                    if signature(os.fstat(descriptor)) != signature(before) or len(data) != before.st_size:
                        raise ImportFailure("source_changed", "Source file changed while reading", path=rel)
                finally:
                    os.close(descriptor)
        except FileNotFoundError as exc:
            raise ImportFailure("missing_resource", "Required source file is missing", path=rel) from exc
        sha = self.used[rel] = digest(data)
        if self.installed_distribution is not None and self.installed_distribution["distribution_files"].get(rel) != sha:
            raise ImportFailure("installed_source_changed", "Instruction source differs from its wheel RECORD", path=rel)
        self.classified.add(rel)
        return data

    def tree(self, rel, *, root_resources=False):
        if rel:
            relative(rel)
        elif not root_resources:
            raise ImportFailure("unsafe_path", "An empty tree path requires an explicit resource root")
        found = []

        def walk(folder, prefix):
            for name in sorted(private_files.list_entries(folder)):
                if root_resources and private_resource(name):
                    continue
                item = relative(prefix + name)
                mode = private_files.stat_entry(folder, name).st_mode
                if stat.S_ISREG(mode):
                    found.append(item)
                elif stat.S_ISDIR(mode):
                    child = private_files.open_child_folder(folder, name)
                    try:
                        walk(child, item + "/")
                    finally:
                        child.close()
                else:
                    raise ImportFailure("unsafe_path", "Source assets must be ordinary files or directories", path=item)

        try:
            with self._directory(rel.split("/") if rel else ()) as folder:
                walk(folder, rel and rel + "/")
        except FileNotFoundError as exc:
            raise ImportFailure("missing_resource", "Required source directory is missing", path=rel) from exc
        return sorted(found)

    def record(self):
        kind = {}
        if self.installed_distribution is not None:
            kind = {"provenance_kind": "installed_distribution", **without(self.installed_distribution, "root")}
        elif self.export_component is not None:
            kind = {"provenance_kind": "committed_export", **{key: self.export_component[key] for key in ("tree", "snapshot_sha256")},
                    "source_manifest_sha256": self.manifest_digest}
        return dict(id=self.id, owner=self.owner, enabled=self.enabled, commit=self.commit, root=str(self.root), **kind,
                    repository_prefix=self.repo_prefix, clean=self.clean, files=dict(sorted(self.used.items())),
                    snapshot_digest=digest(self.used))
