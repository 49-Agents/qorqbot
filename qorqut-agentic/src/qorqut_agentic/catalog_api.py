from __future__ import annotations

import os
import threading
import time
from contextlib import contextmanager
from copy import copy, deepcopy
from types import SimpleNamespace
from typing import Any

from qorqut_system import processes

from .catalog import Selection, load_catalog
from .core import LayerContext
from .errors import (AgenticError, NotFoundError, RevisionConflictError, StateConflictError, UnavailableError,
                     UnsafePathError)
from .files import DiskSource, SharedSource, StaleSource, split_path
from .layout import place
from .schemas import ENTRY_KINDS
from .util import ensure, is_id, is_int, is_ref, load_cache_enabled, sha256_hex, split_frontmatter, text_or_base64

MAX_RESOURCE_BYTES = 1024 * 1024
MAX_ISSUES = 100
SHARED_SECONDS = 10.0  # how long the files may differ by hand from the shared catalog where no scan runs

_building = threading.Lock()  # held to build a shared catalog, always inside the authoring lock


def _forget_building():
    global _building
    _building = threading.Lock()


processes.register_after_fork(_forget_building)


def _content(source):
    return source.files, source.special, source.legacy_nonempty


class CatalogReader:
    def __init__(self, ctx: LayerContext) -> None:
        self.ctx = ctx
        self._local = threading.local()
        # (pid, content, catalog) of the last verified snapshot; a hit is copied to read through its own source.
        self._parsed: tuple | None = None
        self._shared: SimpleNamespace | None = None  # the catalog that all threads read, see ``_reading``

    def _pinned(self):
        """The catalog of this thread's snapshot, which a forked child does not inherit."""
        pid, catalog = getattr(self._local, "snapshot", None) or (None, None)
        return catalog if pid == os.getpid() else None

    def _load(self):
        """The catalog of the files as they are, and whether they are what the scans recorded."""
        source = DiskSource(self.ctx.tree)
        return self._load_from(source), self.ctx.is_recorded(source)

    def _load_from(self, source):
        known = self._parsed if load_cache_enabled() else None
        if known is None or known[:2] != (os.getpid(), _content(source)):
            return load_catalog(source)
        catalog = copy(known[2])
        catalog.source = source
        return catalog

    def _reading(self, read):
        """``read`` of this thread's snapshot, else of the shared catalog, else of one of the files as they are."""
        with self.ctx.store.lock(exclusive=False) as held:
            self.ctx.require_no_recovery(publications_only=True)
            catalog = self._pinned()
            # Inside a change the marker has not moved yet, so nothing is shared.
            if catalog is None and not held.exclusive and load_cache_enabled():
                catalog = self._shared_catalog()
            if catalog is not None:
                try:
                    return read(catalog)
                except StaleSource:
                    self._shared = None
            return read(self._load()[0])

    def _shared_catalog(self):
        """None while the files are known not to be what the scans recorded: a build would not be kept, so no read waits
        for another's and each loads its own."""
        catalog = self._current()
        if catalog is None and not self.ctx.scans().unrecorded:
            with _building:
                catalog = self._current()
                if catalog is None and not self.ctx.scans().unrecorded:
                    catalog = self._build()
        return catalog

    def _current(self):
        """The shared catalog if it was found equal to the files less than ``SHARED_SECONDS`` ago, by its walk or a scan."""
        shared = self._shared
        if shared is None or shared.pid != os.getpid() or self.change_marker() != shared.marker:
            return None
        marker, at = self.ctx.scans().clean
        verified_at = max(shared.verified_at, at) if marker == shared.marker else shared.verified_at
        return shared.catalog if 0 <= time.monotonic() - verified_at < SHARED_SECONDS else None

    def _build(self):
        """The catalog of the files as they are, kept for the next reads if they are what the scans recorded."""
        marker, verified_at = self.change_marker(), time.monotonic()
        catalog, recorded = self._load()
        if recorded and marker is not None:
            catalog = copy(catalog)
            catalog.source = SharedSource(catalog.source)
            self._shared = SimpleNamespace(pid=os.getpid(), marker=marker, verified_at=verified_at, catalog=catalog)
        return catalog

    def snapshot_active(self) -> bool:
        return self._pinned() is not None

    def change_marker(self):
        return self.ctx.change_marker()

    def revision(self):
        pinned = self._pinned()
        if pinned is not None:
            return {"catalog_revision": pinned.revision, "recovery_required": False}
        return self._reading(lambda catalog: {"catalog_revision": catalog.revision,
                                              "recovery_required": bool(self.ctx.pending_change_ids())})

    @contextmanager
    def read_snapshot(self):
        """Pins one catalog for this thread; the end refuses if the files are no longer those of the start."""
        pinned = self._pinned()
        if pinned is not None:
            yield pinned.revision
            return
        changed = "Authored catalogue changed during read snapshot"
        with self.ctx.store.lock(exclusive=False):
            self.ctx.require_no_recovery()
            try:
                catalog = self._load()[0]
                source = catalog.source
                self._local.snapshot = os.getpid(), catalog
                try:
                    yield catalog.revision
                    self.ctx.require_no_recovery()
                    ensure(_content(DiskSource(self.ctx.tree)) == _content(source), changed, RevisionConflictError)
                finally:
                    self._local.snapshot = None
                if load_cache_enabled():
                    self._parsed = os.getpid(), _content(source), catalog
            except (StateConflictError, UnsafePathError, OSError) as exc:
                raise RevisionConflictError(changed) from exc

    def list(self, selection: dict[str, Any] | None = None, query: str | None = None, kinds: list[str] | None = None,
             package_ids: list[str] | None = None, include_unavailable: bool = False, include_inapplicable: bool = False,
             limit: int = 200, offset: int = 0) -> dict[str, Any]:
        chosen = Selection.from_value(selection)
        ensure(isinstance(query, str | None), "query must be a string")
        for field, values in (("kinds", kinds), ("package_ids", package_ids)):
            ensure(values is None or isinstance(values, list) and all(isinstance(item, str) for item in values),
                   f"{field} must be a list of strings")
        ensure(set(kinds or ()) <= set(ENTRY_KINDS), "unknown catalog kind")
        ensure(is_int(limit, 1, 1000), "limit must be an integer between 1 and 1000")
        ensure(is_int(offset, 0), "offset must be a non-negative integer")
        catalog, found = self._reading(lambda catalog: (catalog, catalog.search(
            chosen, query=query, kinds=kinds, package_ids=package_ids, include_unavailable=include_unavailable,
            include_inapplicable=include_inapplicable)))
        return {"catalog_revision": catalog.revision, "selection": chosen.to_dict(),
                "entries": found[offset:offset + limit], "total": len(found), "offset": offset,
                "truncated": offset + limit < len(found),
                "issues": [issue.to_dict() for issue in catalog.issues[:MAX_ISSUES]],
                "issues_truncated": len(catalog.issues) > MAX_ISSUES,
                "recovery_required": bool(self.ctx.pending_change_ids())}

    def read_entry(self, ref: str, selection: dict[str, Any] | None = None,
                   include_dependency_bodies: bool = False) -> dict[str, Any]:
        ensure(is_ref(ref), "ref must be package-id/entry-id", field="ref")
        chosen = Selection.from_value(selection)

        def read(catalog):
            entry = catalog.get(ref)
            ensure(entry, f"no valid catalog entry {ref!r}", NotFoundError, ref=ref, issues=catalog.issues_of(ref))
            described = catalog.describe(entry, chosen)
            ensure(described["available"], f"entry {ref} is unavailable: {'; '.join(described['diagnostics'])}",
                   UnavailableError, ref=ref, diagnostics=described["diagnostics"])
            result = {"entry": described, "resources": [item.to_dict() for item in entry.resources],
                      "catalog_revision": catalog.revision, **self._body(catalog, entry)}
            if entry.definition is not None:
                result["definition"] = deepcopy(entry.definition)
            result["dependencies"] = []
            for name in catalog.dependency_closure(ref):
                needed = catalog.entries[name]
                result["dependencies"].append({"entry": catalog.describe(needed, chosen), **(
                    self._body(catalog, needed) if include_dependency_bodies else {})})
            return result

        return self._reading(read)

    @staticmethod
    def _body(catalog, entry):
        text, encoding = text_or_base64(catalog.source.read(entry.root_path))
        if encoding == "base64":
            return {"body": None, "body_base64": text, "frontmatter": None}
        return {"body": text, "body_base64": None,
                "frontmatter": split_frontmatter(text)[0] if entry.kind == "skill" else None}

    def read_resource(self, package_id: str, path: str, selection: dict[str, Any] | None = None,
                      max_bytes: int = MAX_RESOURCE_BYTES) -> dict[str, Any]:
        result = self._read_files(package_id, [path], selection, max_bytes)[0]
        if isinstance(result, AgenticError):
            raise result
        return result

    def read_resources(self, package_id: str, paths: list[str], selection: dict[str, Any] | None = None,
                       max_bytes: int = MAX_RESOURCE_BYTES) -> dict[str, dict[str, Any]]:
        """``read_resource`` of each path, or ``{"error": ...}`` where that file alone cannot be read."""
        results = self._read_files(package_id, paths, selection, max_bytes)
        return {path: {"error": result.to_dict()} if isinstance(result, AgenticError) else result
                for path, result in zip(paths, results)}

    def _read_files(self, package_id, paths, selection, max_bytes):
        ensure(is_id(package_id), "package_id is not a valid ID", field="package_id")
        ensure(isinstance(paths, list), "paths must be a list of strings")
        for path in paths:
            split_path(path)
        ensure(is_int(max_bytes, 1, 1 << 26), "max_bytes must be an integer between 1 and 67108864")
        if not Selection.from_value(selection).enables(package_id):
            problem = f"package {package_id!r} is not enabled for this selection"
            raise UnavailableError(problem, details={"package_id": package_id, "diagnostics": [problem]})

        def read(catalog):
            results: list[dict[str, Any] | AgenticError] = []
            package = catalog.packages.get(package_id)
            ensure(package, f"no valid package {package_id!r}", NotFoundError, package_id=package_id)
            for path in paths:
                root_path = f"{package.dir}/{path}"
                try:
                    data = self._read_file(catalog, root_path, max_bytes)
                    ensure(data is not None, f"no such resource {path!r} in package {package_id!r}", NotFoundError,
                           package_id=package_id, path=path)
                except AgenticError as exc:
                    results.append(exc)
                    continue
                text, encoding = text_or_base64(data)
                results.append({"package_id": package_id, "path": path, "root_path": root_path,
                                "sha256": sha256_hex(data), "size": len(data), "encoding": encoding, "content": text})
            return results

        return self._reading(read)

    def _read_file(self, catalog, root_path, max_bytes):
        entry = catalog.source.files.get(root_path)
        if self._pinned() is None:
            shared = isinstance(catalog.source, SharedSource)
            if shared and entry and entry.size <= max_bytes:
                return catalog.source.read(root_path, max_bytes=max_bytes)
            data = self.ctx.tree.read(root_path, max_bytes=max_bytes)
            if (entry and entry.sha256) != (data if data is None else sha256_hex(data)):  # changed since the walk
                if shared:
                    raise StaleSource(root_path)
                self.ctx.scans().unrecorded = True
            return data
        if entry is None:
            return None
        ensure(entry.size <= max_bytes, f"file is larger than {max_bytes} bytes: {root_path}", AgenticError,
               code="limit_exceeded", path=root_path, limit=max_bytes)
        try:
            return catalog.source.read(root_path, max_bytes=max_bytes)
        except (AgenticError, OSError) as exc:
            raise RevisionConflictError("Authored resource changed during read snapshot") from exc

    def validate(self, package_ids: list[str] | None = None) -> dict[str, Any]:
        """Always checks everything; ``package_ids`` narrows what is reported."""
        ensure(package_ids is None or isinstance(package_ids, list) and all(map(is_id, package_ids)),
               "package_ids must be a list of valid IDs")
        catalog = self._reading(lambda catalog: catalog)
        issues = [issue for issue in catalog.issues if not package_ids or issue.package_id in package_ids]
        packages = [{"id": item.id, "name": item.name, "description": item.description, "path": item.dir,
                     **place(item.dir), "source": deepcopy(item.source), "manifest_sha256": item.manifest_sha256,
                     "entry_ids": [*item.entry_ids]}
                    for name, item in sorted(catalog.packages.items()) if not package_ids or name in package_ids]
        return {"valid": all(issue.severity != "error" for issue in issues),
                "issues": [issue.to_dict() for issue in issues[:MAX_ISSUES]],
                "issues_truncated": len(issues) > MAX_ISSUES, "packages": packages,
                "entry_count": len(catalog.entries), "catalog_revision": catalog.revision}
