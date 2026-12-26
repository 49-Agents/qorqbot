from __future__ import annotations

import math
import sqlite3
from collections import Counter
from typing import Any

from .catalog import Catalog
from .core import LayerContext
from .errors import NotFoundError, StateConflictError
from .layout import package_of
from .util import check_operation_id, dumps, ensure, is_int, is_text, matches, new_id, unpack

ACTOR_KIND_PATTERN = r"^[a-z][a-z0-9_.-]{0,63}$"
EXTERNAL_ATTRIBUTION = {
    "actor_id": "external/unknown",
    "actor_kind": "external",
    "reason": "Observed by an explicit scan; the author is unknown.",
    "source_refs": [],
    "trust": "external_unknown",
}


def normalize_actor(value: Any, what: str = "actor", also: tuple[str, ...] = ()) -> dict[str, str]:
    """The checked ``{actor_id, actor_kind}`` of a record that may hold the fields ``also``."""
    ensure(isinstance(value, dict), f"{what} must be an object", field=what)
    unknown = set(value) - {"actor_id", "actor_kind", *also}
    ensure(not unknown, f"unknown {what} field(s): {sorted(unknown)}", field=what)
    actor_id, actor_kind = value.get("actor_id"), value.get("actor_kind")
    ensure(is_text(actor_id, 200), f"{what}.actor_id must be a string of 1-200 characters")
    ensure(matches(ACTOR_KIND_PATTERN, actor_kind), f"{what}.actor_kind must match {ACTOR_KIND_PATTERN}")
    return {"actor_id": actor_id, "actor_kind": actor_kind}


def normalize_attribution(value: Any, *, trust: str) -> dict[str, Any]:
    actor = normalize_actor(value, "attribution", ("reason", "source_refs"))
    reason, refs = value.get("reason"), value.get("source_refs", [])
    ensure(is_text(reason, 2000), "attribution.reason must be a string of 1-2000 characters")
    ensure(isinstance(refs, list) and len(refs) <= 50 and all(is_text(ref, 500) for ref in refs),
           "attribution.source_refs must be a list of up to 50 strings")
    return {**actor, "reason": reason, "source_refs": [*refs], "trust": trust}


def package_ids_of(paths: list[str]) -> list[str]:
    return sorted({package_of(path) for path in paths} - {None})


def insert_event(conn: sqlite3.Connection, *, change_id: str, created_at: str, kind: str, attribution: dict[str, Any],
                 files: list[dict[str, Any]], entry_refs: list[str], details: dict[str, Any]) -> int:
    """``files`` hold ``path, action, before_sha256, after_sha256, size``."""
    sequence = conn.execute(
        "INSERT INTO changes(change_id, created_at, kind, actor_id, actor_kind, reason, source_refs, trust, package_ids, "
        "entry_refs, details) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (change_id, created_at, kind, attribution["actor_id"], attribution["actor_kind"], attribution["reason"],
         dumps(attribution["source_refs"]), attribution["trust"], dumps(package_ids_of([item["path"] for item in files])),
         dumps(sorted(entry_refs)), dumps(details))).lastrowid
    for ordinal, item in enumerate(files):
        path, after = item["path"], item["after_sha256"]
        conn.execute("INSERT INTO change_files(change_id, ordinal, path, action, before_sha256, after_sha256) "
                     "VALUES (?,?,?,?,?,?)", (change_id, ordinal, path, item["action"], item["before_sha256"], after))
        if after is None:
            conn.execute("DELETE FROM inventory WHERE path = ?", (path,))
        else:
            conn.execute("INSERT OR REPLACE INTO inventory(path, sha256, size) VALUES (?,?,?)", (path, after, item["size"]))
    return int(sequence)


def event_dict(conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
    files = [dict(zip(("path", "action", "before_sha256", "after_sha256", "commit"), item)) for item in conn.execute(
        "SELECT path, action, before_sha256, after_sha256, commit_id FROM change_files WHERE change_id = ? ORDER BY ordinal",
        (row["change_id"],))]
    event = unpack(row, "source_refs", "package_ids", "entry_refs", "details")
    return {"sequence": event["sequence"], "change_id": event["change_id"], "timestamp": event["created_at"],
            "kind": event["kind"], "attribution": {key: event[key] for key in EXTERNAL_ATTRIBUTION}, "files": files,
            "paths": [item["path"] for item in files], "package_ids": event["package_ids"],
            "entry_refs": event["entry_refs"], "commits": sorted({item["commit"] for item in files if item["commit"]}),
            "details": event["details"]}


def find_event(conn, change_id: str) -> dict[str, Any] | None:
    row = conn.execute("SELECT * FROM changes WHERE change_id = ?", (change_id,)).fetchone()
    return row and event_dict(conn, row)


def entries_touching(catalog: Catalog, paths: set[str]) -> list[str]:
    return sorted(ref for ref, entry in catalog.entries.items()
                  if (entry.file_paths | {catalog.packages[entry.package_id].manifest_path}) & set(paths))


def _head(conn) -> int:
    return conn.execute("SELECT COALESCE(MAX(sequence), 0) FROM changes").fetchone()[0]


def _consumer(conn, name):
    """``(cursor, updated_at)``; the time is ``None`` for a consumer that never moved."""
    row = conn.execute("SELECT cursor, updated_at FROM consumers WHERE name = ?", (name,)).fetchone()
    return tuple(row) if row else (0, None)


class Changes:
    def __init__(self, ctx: LayerContext) -> None:
        self.ctx = ctx

    def list(self, after: int | None = None, limit: int = 100, consumer: str | None = None) -> dict[str, Any]:
        ensure(is_int(limit, 1, 500), "limit must be an integer between 1 and 500")
        with self.ctx.store.reader() as conn:
            if after is None:
                after = 0 if consumer is None else _consumer(conn, check_operation_id(consumer, "consumer"))[0]
            ensure(is_int(after, 0), "after must be a non-negative integer")
            rows = conn.execute("SELECT * FROM changes WHERE sequence > ? ORDER BY sequence LIMIT ?",
                                (after, limit + 1)).fetchall()
            events = [event_dict(conn, row) for row in rows[:limit]]
            return {"changes": events, "after": after, "next_after": events[-1]["sequence"] if events else after,
                    "head": _head(conn), "has_more": len(rows) > limit}

    def get(self, change_id: str) -> dict[str, Any]:
        with self.ctx.store.reader() as conn:
            event = find_event(conn, change_id)
        ensure(event, f"no finalized change {change_id!r}", NotFoundError, change_id=change_id)
        return {"change": event}

    def cursor_head(self) -> int:
        with self.ctx.store.reader() as conn:
            return _head(conn)

    def cursor(self, consumer: str) -> dict[str, Any]:
        check_operation_id(consumer, "consumer")
        with self.ctx.store.reader() as conn:
            position, updated_at = _consumer(conn, consumer)
            return {"consumer": consumer, "cursor": position, "exists": updated_at is not None, "updated_at": updated_at,
                    "head": _head(conn)}

    def advance_cursor(self, consumer: str, sequence: int, expected_cursor: int | None = None) -> dict[str, Any]:
        check_operation_id(consumer, "consumer")
        ensure(is_int(sequence, 0), "sequence must be a non-negative integer")
        with self.ctx.store.transaction() as conn:
            head, current = _head(conn), _consumer(conn, consumer)[0]
            ensure(expected_cursor in (None, current), "the consumer cursor is not at the expected position",
                   StateConflictError, reason="cursor_changed", expected=expected_cursor, current=current)
            ensure(sequence <= head, "cannot advance a cursor past the newest finalized change", StateConflictError,
                   reason="beyond_head", sequence=sequence, head=head)
            ensure(sequence >= current, "cursors only move forward", StateConflictError, reason="cursor_regress",
                   sequence=sequence, current=current)
            now = self.ctx.now()
            conn.execute("INSERT OR REPLACE INTO consumers(name, cursor, updated_at) VALUES (?,?,?)",
                         (consumer, sequence, now))
        return {"consumer": consumer, "cursor": sequence, "previous": current, "head": head, "updated_at": now}

    def scan(self, attribution: dict[str, Any] | None = None, *, lock_timeout: float = 30.0) -> dict[str, Any]:
        ensure(isinstance(lock_timeout, (int, float)) and not isinstance(lock_timeout, bool)
               and 0 <= lock_timeout < math.inf, "lock_timeout must be a finite non-negative number")
        author = EXTERNAL_ATTRIBUTION if attribution is None else normalize_attribution(
            attribution, trust=self.ctx.attribution_source)
        with self.ctx.writing(lock_timeout) as held:
            result = self.scan_locked(author)
            held.unchanged = self.ctx.note_scan(result)  # last, so that whatever fails before it counts as a change
            return result

    def scan_locked(self, attribution: dict[str, Any], paths: set[str] | None = None) -> dict[str, Any]:
        """The caller holds the exclusive lock."""
        with self.ctx.store.transaction() as conn:
            return self._scan_connection(conn, attribution, paths=paths)

    def _scan_connection(self, conn, attribution, *, paths=None, change_id=None, created_at=None, details=None):
        """``scan_locked`` in the caller's transaction."""
        tree = self.ctx.tree
        known = dict(map(tuple, conn.execute("SELECT path, sha256 FROM inventory")))
        if paths is None:
            files, special = tree.inventory()
        else:
            kinds = {path: tree.kind(path) for path in sorted(paths)}
            files = {path: tree.digest(path) for path, kind in kinds.items() if kind == "file"}
            special = {path: kind for path, kind in kinds.items() if kind in ("symlink", "other")}
            known = {path: sha for path, sha in known.items() if path in paths}
        found = []
        for path in sorted({*files, *known}):
            entry, before = files.get(path), known.get(path)
            after = entry and entry.sha256
            if before != after:
                found.append({"path": path, "action": "create" if before is None else "edit" if after else "delete",
                              "before_sha256": before, "after_sha256": after, "size": entry.size if entry else 0})
        counts = Counter(item["action"] for item in found)
        result = {"change": None, "created": counts["create"], "modified": counts["edit"], "deleted": counts["delete"],
                  "skipped": [{"path": path, "kind": kind} for path, kind in sorted(special.items())]}
        if not found:
            return {**result, "head": _head(conn)}
        change_id = change_id or new_id("chg")
        head = insert_event(
            conn, change_id=change_id, created_at=created_at or self.ctx.now(), kind="external_scan",
            attribution=attribution, files=found,
            entry_refs=entries_touching(self.ctx.load_catalog_locked(), {item["path"] for item in found}),
            details={"observed": "net change between the recorded inventory and the files on disk", **(details or {})})
        return {**result, "change": find_event(conn, change_id), "head": head}

    def link_commit(self, commit_id: str, committed: dict[str, str | None]) -> int:
        """``committed`` maps a path to the SHA-256 it has in the commit, ``None`` for a deletion."""
        with self.ctx.store.transaction() as conn:
            return self._link_commit_connection(conn, commit_id, committed)

    def _link_commit_connection(self, conn, commit_id, committed, *, change_id=None):
        # Up to the last change of a path that left what was committed; the earlier ones went into it.
        linked = 0
        for path, sha in committed.items():
            linked += conn.execute(
                "UPDATE change_files SET commit_id = :commit WHERE path = :path AND commit_id IS NULL "
                "AND (:change IS NULL OR change_id = :change) AND rowid <= (SELECT MAX(rowid) FROM change_files "
                "WHERE path = :path AND commit_id IS NULL AND (:change IS NULL OR change_id = :change) "
                "AND after_sha256 IS :sha)",
                {"commit": commit_id, "path": path, "change": change_id, "sha": sha}).rowcount
        return linked
