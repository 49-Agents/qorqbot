from contextlib import contextmanager
from dataclasses import dataclass
import json
import logging
import os
from pathlib import Path
import stat
from uuid import uuid4

from qorqut_operations.errors import DomainError
from qorqut_operations.storage.database import labelled
from qorqut_operations.storage.safe_io import directory
from qorqut_system import locks, private_files

from . import _areas
from ._capture import REGULAR, Capture, blob_hash
from ._git import REF, Git
from .catalog import ExportCatalog
from .fields import HistoryCompositionError

_LOGGER = logging.getLogger(__name__)
LOCK, STATUS, CACHE = "history.lock", "history-status.json", "history-files.json"
CACHE_VERSION = 1
LISTED = 200


def _incompatible(message):
    return DomainError("history_incompatible", message)


def _uninitialized():
    return DomainError("history_uninitialized", "History has not been initialized")


def _still(folder, path):
    """Whether ``path`` leads to the open ``folder``, and not through a link."""
    try:
        return os.path.samestat(private_files.stat_folder(path), private_files.stat_folder(folder))
    except OSError:
        return False


@dataclass
class _Site:
    """The open operations root and runtime folder, for one call; ``name`` is the repository's in the runtime folder."""

    operations: Path
    root: object
    path: Path
    runtime: object
    name: str
    git_options: dict
    repository: tuple | None = None  # its stat, once seen

    def guard(self):
        """Refuses to go on when a path that Git is about to use no longer leads to what was opened."""
        if not (_still(self.root, self.operations) and _still(self.runtime, self.path)):
            raise _incompatible("The history runtime location was replaced while in use")
        try:
            info = private_files.stat_entry(self.runtime, self.name)
        except FileNotFoundError:
            return
        if not stat.S_ISDIR(info.st_mode):
            raise _incompatible("The history repository location is not a plain directory")
        self.repository = self.repository or info
        if not os.path.samestat(info, self.repository):
            raise _incompatible("The history repository was replaced while in use")

    def git(self, name=None):
        return Git(self.path / (name or self.name), guard=self.guard, **self.git_options)

    def initialized(self):
        try:
            return bool(private_files.stat_entry(self.runtime, self.name))
        except FileNotFoundError:
            return False

    def read(self, name):
        """The saved mapping, None when there is no usable one, and whether the file could be read."""
        try:
            file = private_files.open_read(self.runtime, name)
        except FileNotFoundError:
            return None, True
        except OSError:
            return None, False
        try:
            with os.fdopen(file, "rb") as stream:
                value = json.load(stream)
        except ValueError:
            return None, True
        except OSError:
            return None, False
        return value if isinstance(value, dict) else None, True

    def write(self, name, value, problem):
        """Whether it was saved: these files only help, so a failure never undoes a committed snapshot."""
        content = json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
        try:
            private_files.replace_entry(self.runtime, name, content, prefix=f".{name}.")
        except OSError:
            _LOGGER.error(problem)
            return False
        return True

    def record(self, state, at, outcome, commit, error=None, **values):
        return self.write(STATUS, {
            "state": state, "recorded_commit": commit, "error": error,
            "last_attempt": {"at": at, "outcome": outcome, "commit": commit, "error": error}, **values,
        }, "History status could not be saved")


def _failure(error):
    if isinstance(error, DomainError):
        return error
    text = str(error)[:200]
    if isinstance(error, HistoryCompositionError):
        return DomainError("history_composition_invalid", "The history export composition is invalid",
                           details={"message": text})
    return DomainError("history_failed", "History snapshot failed unexpectedly", retryable=True,
                       details={"type": type(error).__name__, "message": text})


def _observation(head=None, recorded=None, ref_error=None, status_error=None):
    consistent = ref_error is None and status_error is None and head == recorded
    observation = {"ref_commit": head, "recorded_commit": recorded, "ref_error": ref_error,
                   "status_error": status_error, "consistent": consistent}
    if not consistent:
        observation["note"] = (
            "The history ref differs from the last recorded status, or it could not be observed: a snapshot may have "
            "committed without its advisory status being saved, or another writer moved the ref.")
    return observation


def _listing(name, pairs):
    return {name: [{"path": path, "reason": reason} for path, reason in pairs[:LISTED]], f"{name}_total": len(pairs)}


class History:
    """``locations()`` gives the absolute paths of the operations root and of the repository in its runtime folder,
    ``resolve_areas(areas)`` one ``ResolvedArea`` for each area in order, ``safe_segment(name)`` whether an ID or slug is
    one safe path segment, ``areas(uow)`` the areas inside the unit of the export, ``clock()`` the ISO 8601 UTC time."""

    def __init__(self, database, *, locations, resolve_areas, safe_segment, catalog, areas, clock, git_runner=None,
                 git_timeout=300):
        if not (callable(locations) and callable(resolve_areas) and callable(safe_segment)):
            raise TypeError("History needs the host's locations, area resolver and safe-segment validator")
        if not isinstance(catalog, ExportCatalog):
            raise TypeError("History needs the trusted ExportCatalog")
        if not (callable(areas) and callable(clock)):
            raise TypeError("History needs a trusted area provider and a clock")
        self._database, self._catalog, self._areas, self._clock = database, catalog, areas, clock
        self._locations, self._resolve_areas, self._safe_segment = locations, resolve_areas, safe_segment
        self._git_options = {"runner": git_runner, "timeout": git_timeout}
        # {table: (fingerprint, {tree path: blob ID})} of the last snapshot that got to its end.
        self._written = {}

    def _place(self):
        placed = self._locations()
        try:
            operations, repository = placed
            return Path(operations), Path(repository)
        except (TypeError, ValueError) as error:
            raise DomainError("history_unavailable", "The history location is not available",
                              details={"reason": "invalid_location"}) from error

    @contextmanager
    def _open(self, *, create=False):
        operations, repository = self._place()
        path = repository.parent
        if path.parent != operations or path == operations:
            raise DomainError("history_unavailable", "The history location is not directly inside the runtime directory")
        try:
            if not operations.is_absolute():
                raise ValueError("The operations root is relative")
            with directory(operations) as opened:
                root = private_files.duplicate_folder(opened)
        except (OSError, ValueError, DomainError) as error:
            raise DomainError("history_unavailable", "The operations root is not an available directory") from error
        try:
            if create:
                try:
                    private_files.make_folder(root, path.name)
                except FileExistsError:
                    pass
            try:
                runtime = private_files.open_child_folder(root, path.name)
            except FileNotFoundError as error:
                raise _uninitialized() from error
            except OSError as error:
                raise _incompatible("The runtime location is not a plain directory") from error
            try:
                yield _Site(operations, root, path, runtime, repository.name, self._git_options)
            finally:
                runtime.close()
        finally:
            root.close()

    @contextmanager
    def _exclusive(self, *, create=False):
        with self._open(create=create) as site:
            try:
                lock = locks.open_lock(site.runtime, LOCK)
            except OSError as error:
                raise _incompatible("The history lock location is not a plain file") from error
            try:
                try:
                    lock.acquire(exclusive=True, wait=False)
                except BlockingIOError as error:
                    raise DomainError("history_busy", "Another history operation is running", retryable=True) from error
                yield site
            finally:
                lock.close()

    @contextmanager
    def locked(self):
        """Keeps every snapshot and initialization out for the block."""
        with self._exclusive():
            yield

    def initialize(self):
        with self._exclusive(create=True) as site:
            created = not site.initialized()
            if created:
                self._create(site)
            else:
                site.git().validate()
            if site.read(STATUS)[0] is None:
                site.write(STATUS, {"state": "ready", "recorded_commit": None}, "History status could not be saved")
        return {**self.status(), "created": created}

    @staticmethod
    def _create(site):
        # Built beside its final name, so that an interrupted creation leaves no half-made history.
        temporary = f".history-init-{uuid4().hex}"
        private_files.make_folder(site.runtime, temporary)
        try:
            git = site.git(temporary)
            git.create()
            git.validate()
            private_files.rename_entry(site.runtime, temporary, site.name)
        except BaseException:
            private_files.remove_tree(site.runtime, temporary, ignore_errors=True)
            raise

    def validate(self):
        """Raises unless the repository is exactly what ``initialize`` creates; changes nothing and takes no lock."""
        with self._open() as site:
            if not site.initialized():
                raise _uninitialized()
            site.git().validate()
        return {**self.status(), "valid": True}

    def status(self):
        """Never raises for Git or for the saved status."""
        kept = {"last_attempt": None, "last_complete": None, "consecutive_failures": 0, "last_snapshot": None,
                "error": None}
        report = {"state": "uninitialized", "initialized": False, "repository": None, "ref": REF, "commit": None, **kept,
                  "observation": _observation()}
        try:
            report["repository"] = str(self._place()[1])
            with self._open() as site:
                stored, readable = site.read(STATUS)
                if not site.initialized():
                    return report
                head = ref_error = None
                try:
                    head = site.git().head()
                except DomainError as error:
                    ref_error = error.code
        except DomainError as error:
            if error.code != "history_uninitialized":
                report.update(state="unavailable", error={"code": error.code})
            return report
        stored = stored or {}
        report |= {key: stored.get(key, default) for key, default in kept.items()}
        report |= {"initialized": True, "state": stored.get("state", "ready"), "commit": head,
                   "observation": _observation(head, stored.get("recorded_commit"), ref_error,
                                               None if readable else "unreadable")}
        return report

    def snapshot(self):
        """Commits the rows and files as they are now, if they changed. A failure is recorded for ``status`` and raised."""
        with self._exclusive() as site:
            if not site.initialized():
                raise _uninitialized()
            at = self._clock()
            try:
                summary = self._take(site, at)
            except Exception as error:
                failure = _failure(error)
                prior = site.read(STATUS)[0] or {}
                site.record("failed", at, "failed", prior.get("recorded_commit"), {**failure.to_dict(), "at": at},
                            last_complete=prior.get("last_complete"), last_snapshot=prior.get("last_snapshot"),
                            consecutive_failures=prior.get("consecutive_failures", 0) + 1)
                if failure is error:
                    raise
                raise failure from error
            commit = summary["commit"]
            if summary["complete"]:
                state, outcome, last_complete = "ok", "complete", {"at": at, "commit": commit}
            else:
                state = outcome = "incomplete"
                last_complete = (site.read(STATUS)[0] or {}).get("last_complete")
            recorded = site.record(state, at, outcome, commit, last_complete=last_complete, last_snapshot=summary,
                                   consecutive_failures=0)
            return {**summary, "status_recorded": recorded}

    def _read(self, held):
        with labelled(self._database, "history.snapshot_read"), self._database.read() as uow:
            exported = self._catalog.export(uow, held)
            areas = self._areas(uow)
            try:
                areas = iter(areas)
            except TypeError:
                raise _areas.invalid("The area provider must return an iterable of typed areas") from None
            areas = tuple(areas)  # a generator may still read through the unit
        return exported, _areas.validate(areas, self._safe_segment)

    def _take(self, site, at):
        git = site.git()
        git.validate()
        base = git.head()
        saved = git.entries(base)
        written, self._written = self._written, {}
        # A table may count as unchanged only while the history still has each of its files as it was written.
        exported, selection = self._read({
            table: fingerprint for table, (fingerprint, files) in written.items()
            if all(saved.get(path) == (REGULAR, oid) for path, oid in files.items())})
        areas = _areas.check_resolved(selection, self._resolve_areas(selection))
        cache = site.read(CACHE)[0] or {}
        capture = Capture(git, saved, cache.get("files", {}) if cache.get("version") == CACHE_VERSION else {},
                          excluded=frozenset().union(*(area.excluded for area in areas)))
        for area in areas:
            if area.parts is None:
                capture.exclude_area(area.label, area.blocked)
            else:
                capture.scan_area(site.root, area.parts)

        def store(files):
            stored = {path: blob_hash(len(data), data).hexdigest() for path, data in files.items()}
            for path, oid in stored.items():
                if saved.get(path) != (REGULAR, oid):
                    git.write_blob(data=files[path])
            return stored

        held = {name: written[name] for name in exported.unchanged}
        held |= {name: (table.fingerprint, store(table.files())) for name, table in exported.tables.items()}
        manifest = store({"database/manifest.json": exported.manifest_bytes() + b"\n"})
        entries = {path: (REGULAR, oid) for files in (*(files for _, files in held.values()), manifest)
                   for path, oid in files.items()}
        entries |= capture.finish()

        site.guard()
        tree = git.build_tree(entries, site.path)
        changed = base is None or tree != git.tree_of(base)
        commit, rows, missing = base, exported.counts(), exported.missing
        if changed:
            omitted = sorted(entries.keys() - git.entries(tree).keys())
            if omitted:
                raise DomainError("history_git_failed", "Git omitted paths from the history tree", retryable=True,
                                  details={"omitted": omitted[:5], "count": len(omitted)})
            message = (f"Qorqut operations history snapshot {at}\n\nDatabase rows: {sum(rows.values())}\n"
                       f"Files: {capture.files} ({capture.bytes} bytes)\n")
            if missing:
                message += f"Incomplete table coverage: {len(missing)} unclassified tables\n"
            if capture.incomplete:
                message += f"Incomplete capture: {len(capture.incomplete)} paths not captured this time\n"
            commit = git.commit(tree, base, message, at)
            git.advance(commit, base)
        try:
            git.pack_if_needed()
        except DomainError:
            _LOGGER.exception("History packing failed; the snapshot is retained")
        site.write(CACHE, {"version": CACHE_VERSION, "files": capture.fresh},
                   "History file cache could not be saved; the next snapshot rereads files")
        self._written = {name: entry for name, entry in held.items() if entry[0] is not None}
        schema, files_complete = exported.schema, not capture.incomplete
        return {
            "changed": changed, "commit": commit, "previous_commit": base, "tree": tree,
            "complete": files_complete and not missing, "files_complete": files_complete,
            "coverage_complete": not missing, "retryable": not files_complete, "captured_at": at,
            "format": {"name": exported.format, "version": exported.version},
            "schema": {"name": schema.name, "version": schema.version, "digest": schema.digest},
            "rows": rows,
            "coverage": {"complete": not missing, "missing": [*missing[:LISTED]], "missing_total": len(missing)},
            "areas": [area.label for area in areas],
            "files": {"included": capture.files, "bytes": capture.bytes},
            **_listing("exclusions", capture.exclusions), **_listing("incomplete", capture.incomplete),
        }
