"""Bounded reads of the Context documents, with a text index that can be rebuilt at any time from the files. Changed files are noticed
and never written back to the register."""

from __future__ import annotations

import base64
from contextlib import contextmanager
import json
import re
import sqlite3

from markdown_it import MarkdownIt

from qorqut_operations.application.plans import IDENTITY, PAGE, TEXT, UUID, page, rows
from qorqut_operations.contracts import canonical_bytes, canonical_hash
from qorqut_operations.errors import DomainError, require
from qorqut_operations.records import public_ids
from qorqut_operations.records.locate import marks
from qorqut_operations.storage.repositories import decode_row
from .materials import FILTERS as MATERIAL_FILTERS, classification, matches
from .serialization import split_document
from .store import bare, projection, require_ready, sha256

KINDS = {"context_topic", "context_note", "context_person", "context_upload", "context_dump", "context_map", "context", "pillar", "content",
         "shared_instruction"}
FILTERS = {**MATERIAL_FILTERS, "scope": {"enum": ["project", "shared", "all"]}, "kind": TEXT, "topic_id": UUID, "person_id": UUID,
           "include_archived": {"type": "boolean"}}
CURSOR = {"type": "string", "maxLength": 2000}
LINE = {"type": "integer", "minimum": 1, "maximum": 2000000}
READ_ARGUMENTS = {
    "context_list": {**PAGE, **FILTERS},
    "context_search": {**PAGE, **FILTERS, "query": {**TEXT, "maxLength": 500}, "refresh_cursor": CURSOR},
    "context_get": {"document_id": IDENTITY, "scope": FILTERS["scope"], "cursor": CURSOR, "heading": {**TEXT, "maxLength": 300},
                    "start_line": LINE, "end_line": LINE, "max_chars": {"type": "integer", "minimum": 100, "maximum": 12000}},
}
# The limits of one refresh of the index: documents looked at, documents indexed again, and their bytes.
MAX_SCAN = 2000
MAX_REBUILD = 64
MAX_READ_BYTES = 8_000_000
MAX_MATCHES = 2000
MAX_RESPONSE_BYTES = 48000
AMONG = "id IN (SELECT value FROM json_each(?))"


def outside():
    return DomainError("not_found", "Document is not in the selected context library")


def token(value):
    return base64.urlsafe_b64encode(canonical_bytes(value)).decode()


def untoken(value, binding):
    try:
        decoded = json.loads(base64.urlsafe_b64decode(value.encode("ascii")))
        if not isinstance(decoded, dict) or decoded.get("binding") != binding:
            raise ValueError
    except (ValueError, TypeError) as exc:
        raise DomainError("validation_error", "Cursor belongs to a different query, scope or document version") from exc
    return decoded


def offset_of(cursor, binding, maximum, message):
    offset = untoken(cursor, binding).get("offset") if cursor else 0
    require(type(offset) is int and 0 <= offset <= maximum, message)
    return offset


def signature(path):
    """What changes with a file: device, inode, size, and the times of its content and of its entry."""
    stat = path.stat()
    return [stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns]


def identity_presentation(item, row, ctx, uow):
    return item


def _asked(ctx, args):
    """What a cursor depends on besides the documents."""
    return {"query": {name: value for name, value in args.items() if name not in ("cursor", "refresh_cursor", "limit", "max_chars")},
            "project_id": ctx.project_id, "allowed": sorted(ctx.allowed_project_ids), "global": sorted(ctx.global_capabilities)}


def _headings(body):
    tokens = MarkdownIt("commonmark").parse(body)
    return [{"title": text.content[:300], "line": heading.map[0] + 1, "level": int(heading.tag[1:])}
            for heading, text in zip(tokens, tokens[1:]) if heading.type == "heading_open"]


class SourceLibrary:
    def __init__(self, store, *, present=identity_presentation):
        """``present(item, row, ctx, uow)`` adds to each item that is read what the host has published about it."""
        if not callable(present):
            raise TypeError("The source library presentation is a callable present(item, row, ctx, uow)")
        self.store, self.present = store, present
        self.cache_path = store.database.path.parent / "context-search.sqlite3"

    @contextmanager
    def cache(self):
        """The index, in a database of its own that neither transactions nor exports and backups include."""
        db = None
        try:
            db = sqlite3.connect(self.cache_path, timeout=2)
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("CREATE TABLE IF NOT EXISTS sources "
                       "(id TEXT PRIMARY KEY, binding TEXT NOT NULL, stat TEXT, digest TEXT, status TEXT NOT NULL)")
            db.execute("CREATE VIRTUAL TABLE IF NOT EXISTS search USING fts5(id UNINDEXED, title, body)")
            yield db
            db.commit()
        except sqlite3.Error as exc:
            if db is not None:
                db.rollback()
            raise DomainError("context_index_unavailable", "Context search cache is unavailable", retryable=True) from exc
        finally:
            if db is not None:
                db.close()

    @staticmethod
    def eligible(row):
        shared = row["namespace"] == "global" and row["path"].startswith(("context/", "files/instructions/"))
        return row["kind"] in KINDS and row["owning_agent_id"] is None and (row["project_id"] is not None or shared)

    @staticmethod
    def require_shared(ctx):
        require("read_global_context" in ctx.global_capabilities, "Shared context capability is not granted", "forbidden")

    def namespaces(self, ctx, args):
        """The project ids to read from; None is the shared library."""
        scope = args.get("scope", "project" if ctx.project_id else "shared")
        require(scope == "shared" or ctx.project_id, "Select a project for its context library", "scope_required")
        if scope != "project":
            self.require_shared(ctx)
        return {"project": [ctx.project_id], "shared": [None], "all": [ctx.project_id, None]}[scope]

    def excerpt(self, ctx, args, uow):
        """The start of the document that ``context_get`` would read, at the cost of that one document, for a caller in a write
        transaction. ``present`` does not apply."""
        found = (uow.repository("documents", project_id=project).get(args["document_id"]) for project in self.namespaces(ctx, args))
        row = next((row for row in found if row is not None and self.eligible(row)), None)
        if row is None:
            raise outside()
        row = {**row, "metadata_json": projection(row, uow)}
        body, observed = self._opened(row, uow)
        part = body[:args.get("max_chars", 6000)]
        return {"document": {**self.summary(row), **observed, "body": part}, "complete": len(part) == len(body)}

    def select(self, ctx, args, uow):
        found = [row for project in self.namespaces(ctx, args)
                 for row in rows(uow, "documents", project, where=f"kind IN {marks(KINDS)} AND owning_agent_id IS NULL",
                                 parameters=sorted(KINDS))
                 if self.eligible(row) and (args.get("include_archived") or not row["archived"])]
        return sorted(({**row, "metadata_json": projection(row, uow)} for row in found), key=lambda row: row["id"])

    @staticmethod
    def filtered(row, args):
        metadata = row["metadata_json"]
        return (matches(classification(row), args) and args.get("kind", row["kind"]) == row["kind"]
                and ("topic_id" not in args or args["topic_id"] in metadata.get("topic_ids", []))
                and ("person_id" not in args or args["person_id"] in metadata.get("people", [])))

    @staticmethod
    def summary(row):
        metadata = row["metadata_json"]
        topic = metadata.get("topic_id")
        return {**classification(row), "id": row["id"], "project_id": row["project_id"],
                "scope": "project" if row["project_id"] else "shared", "kind": row["kind"],
                "title": str(metadata.get("title", metadata.get("name", row["path"])))[:240],
                "summary": str(metadata.get("summary", ""))[:400], "revision": row["revision"], "content_hash": row["content_hash"],
                "availability": row["availability"],
                "filing_status": metadata.get("status") if row["kind"] in ("context_upload", "context_dump") else None,
                "topic_id": str(topic)[:64] if topic else None, "topic_ids": metadata.get("topic_ids", []),
                "parent_ids": metadata.get("parent_ids", []), "archived": bool(row.get("archived")),
                "people_ids": [str(person)[:64] for person in metadata.get("people", [])[:20]]}

    @staticmethod
    def binding(row):
        return canonical_hash([row[name] for name in ("project_id", "namespace", "path", "kind", "revision", "content_hash", "availability",
                                                      "metadata_json")])

    def path(self, row, uow):
        return self.store._row_path(row, uow)

    def observe(self, row, uow):
        """The body, the hash of the file, its ``signature`` and its size."""
        require_ready(row, "Context document")
        path = self.path(row, uow)
        before, raw = signature(path), self.store.read_bytes(row, uow)
        require(signature(path) == before, "Context source changed during reading", "revision_conflict", retryable=True)
        return split_document(raw)[1], sha256(raw), before, len(raw)

    def _opened(self, row, uow):
        try:
            body, digest, _, _ = self.observe(row, uow)
        except OSError as exc:
            raise DomainError("document_unavailable", "Registered context source is unavailable") from exc
        return body, self._observed(row, digest)

    @staticmethod
    def _observed(row, digest):
        return {"content_hash": digest, "metadata_stale": digest != bare(row["content_hash"])}

    def reconcile(self, db, selected, args, binding, uow):
        """Brings the index up to date from where ``refresh_cursor`` left off. Returns the next such cursor and whether any
        document is left."""
        start = 0
        if args.get("refresh_cursor"):
            after = untoken(args["refresh_cursor"], binding).get("after")
            require(isinstance(after, str), "Invalid context refresh cursor")
            start = next((index for index, row in enumerate(selected, 1) if row["id"] == after), 0)
            require(start, "Context refresh source is no longer selected")
        checked = indexed = size_read = 0
        for row in selected[start:]:
            if checked >= MAX_SCAN or indexed >= MAX_REBUILD or size_read >= MAX_READ_BYTES:
                break
            old, bind = db.execute("SELECT * FROM sources WHERE id = ?", (row["id"],)).fetchone(), self.binding(row)
            stat, digest, body, status = None, None, "", "unavailable"
            try:
                stat = signature(self.path(row, uow))
                if (old and old["status"] != "unavailable" and row["availability"] == "ready"
                        and (old["binding"], old["stat"]) == (bind, json.dumps(stat))):
                    checked += 1
                    continue
                if checked and stat[2] + size_read > MAX_READ_BYTES:
                    break
                body, digest, stat, size = self.observe(row, uow)
                size_read += size
                status = "current" if digest == bare(row["content_hash"]) else "stale"
            except (DomainError, OSError):
                pass
            db.execute("DELETE FROM search WHERE id = ?", (row["id"],))
            if digest is not None:
                db.execute("INSERT INTO search(id,title,body) VALUES (?,?,?)", (row["id"], self.summary(row)["title"], body))
            db.execute("INSERT OR REPLACE INTO sources VALUES (?,?,?,?,?)", (row["id"], bind, json.dumps(stat), digest, status))
            checked, indexed = checked + 1, indexed + 1
        pending = start + checked < len(selected)
        return token({"binding": binding, "after": selected[start + checked - 1]["id"]}) if pending and checked else None, pending

    def read(self, operation, ctx, args, uow):
        if operation == "context_get":
            selected, identity = self.select(ctx, {**args, "include_archived": True}, uow), args["document_id"]
            # Assemblies without a host may have no register of public names; its historical names have five characters.
            named = 5 <= len(identity) <= 6 and {"public_ids", "tasks"} <= uow.database.assembly.tables.keys()
            found = public_ids.resolve(uow.connection, identity) if named else None
            wanted = {identity, found[1] if found and found[0] == "record" else identity}
            candidates = [row for row in selected if row["id"] in wanted]
            # An id can also be the public name of another document: then neither is meant for sure.
            if len(candidates) != 1:
                raise outside()
            row = candidates[0]
            args = {**args, "document_id": row["id"]}
            return self.get(row, args, self.document_binding(row, ctx, args), ctx, uow)
        selected = self.select(ctx, args, uow)
        binding = canonical_hash({"sources": [(row["id"], self.binding(row)) for row in selected], **_asked(ctx, args)})
        if operation != "context_list":
            return self.search(selected, args, binding, ctx, uow)
        listed = {row["id"]: row for row in selected if self.filtered(row, args)}
        values = [self.summary(row) for row in listed.values()]

        def taken(limit):
            return page(values, {**args, "limit": limit}, binding, operation, key=lambda item: (item["id"],), reverse=False)

        chosen, cursor = taken(min(args.get("limit", 30), 50))
        items, used = [], 0
        for item in chosen:
            item = self.present(item, listed[item["id"]], ctx, uow)
            used += len(canonical_bytes(item))
            if items and used > MAX_RESPONSE_BYTES:
                cursor = taken(len(items))[1]
                break
            items.append(item)
        return {"items": items, "next_cursor": cursor, "total": len(values), "projection": "registered_metadata"}

    @staticmethod
    def document_binding(row, ctx, args):
        """Without the revision and metadata, which filing changes while the body that a reader pages through stays the same."""
        return canonical_hash({"document": [row["id"], row["project_id"], row["kind"]], **_asked(ctx, args)})

    def refresh_managed(self, identities, uow):
        """Indexes documents that were just written. A failure does not matter, since every search checks the index."""
        if not identities:
            return
        found = (decode_row(uow.connection.execute("SELECT * FROM documents WHERE id = ?", (identity,)).fetchone())
                 for identity in sorted(identities))
        # The file receipt makes them ready only when this transaction ends.
        selected = [{**row, "availability": "ready"} for row in found if row and self.eligible(row)]
        try:
            with self.cache() as db:
                for table in ("sources", "search"):
                    db.executemany(f"DELETE FROM {table} WHERE id = ?", [(identity,) for identity in identities])
                self.reconcile(db, selected, {}, "managed", uow)
        except DomainError:
            pass

    def search(self, selected, args, binding, ctx, uow):
        terms = list(dict.fromkeys(re.findall(r"\w+", args["query"].casefold())))
        require(1 <= len(terms) <= 32, "Search needs 1 to 32 words")
        allowed = {row["id"]: row for row in selected}
        in_scope = [identity for identity, row in allowed.items() if self.filtered(row, args)]
        with self.cache() as db:
            refresh, pending = self.reconcile(db, selected, args, binding, uow)
            sources = {row["id"]: row for row in db.execute(f"SELECT * FROM sources WHERE {AMONG} ORDER BY id", (json.dumps([*allowed]),))}
            unknown = {identity for identity, row in allowed.items()
                       if identity not in sources or sources[identity]["binding"] != self.binding(row)}
            stale = sum(row["status"] != "current" for row in sources.values())
            generation = canonical_hash([(identity, row["binding"], row["digest"], row["status"]) for identity, row in sources.items()])
            cursor_binding = canonical_hash([binding, generation])
            offset = offset_of(args.get("cursor"), cursor_binding, MAX_MATCHES, "Invalid context result cursor")
            # Nothing outside the caller's scope is matched, counted or scored.
            results = db.execute(f"SELECT id, title FROM search WHERE search MATCH ? AND {AMONG} ORDER BY id LIMIT ?", (
                " AND ".join(f'"{term}"' for term in terms), json.dumps(in_scope), MAX_MATCHES + 1)).fetchall()
            limited = len(results) > MAX_MATCHES
            found = sorted((-sum(term in result["title"].casefold() for term in terms), result["id"])
                           for result in results if result["id"] not in unknown)[:MAX_MATCHES]
            items, used, size_read, following = [], 0, 0, offset
            for _, identity in found[offset:offset + min(args.get("limit", 20), 50)]:
                row = allowed[identity]
                try:
                    if size_read + signature(self.path(row, uow))[2] > MAX_READ_BYTES:
                        break
                    body, digest, _, size = self.observe(row, uow)
                    size_read += size
                except (DomainError, OSError):
                    pending = True
                    following += 1
                    continue
                require(digest == sources[identity]["digest"],
                        "Search source changed during retrieval; repeat the search", "revision_conflict", retryable=True)
                folded = body.casefold()
                at = max(0, min((folded.find(term) for term in terms if term in folded), default=0) - 100)
                item = self.present({**self.summary(row), "excerpt": body[at:at + 500], **self._observed(row, digest),
                                     "line": body.count("\n", 0, at) + 1}, row, ctx, uow)
                used += len(canonical_bytes(item))
                if items and used > MAX_RESPONSE_BYTES:
                    break
                items.append(item)
                following += 1
            reasons = [reason for reason, holds in (("refresh_incomplete", pending or unknown), ("source_drift_or_unavailable", stale),
                                                    ("match_limit", limited)) if holds]
            cursor = token({"binding": cursor_binding, "offset": following}) if following < len(found) else None
            return {"items": items, "next_cursor": cursor, "refresh_cursor": refresh, "complete": not reasons, "incomplete_reasons": reasons,
                    "matched": len(found), "generation": generation,
                    "coverage": {"selected": len(selected), "indexed": len(sources), "stale_or_unavailable": stale},
                    "observation": "File checks span the refresh pass; this is not an atomic filesystem snapshot."}

    def get(self, row, args, binding, ctx, uow):
        body, observed = self._opened(row, uow)
        lines, headings = body.splitlines(keepends=True), _headings(body)
        start, end = args.get("start_line", 1) - 1, args.get("end_line", len(lines))
        require("end_line" not in args or end > start, "End line precedes start line")
        if "heading" in args:
            require("start_line" not in args and "end_line" not in args, "Choose a heading or a line range")
            named = [index for index, heading in enumerate(headings) if heading["title"] == args["heading"]]
            require(len(named) == 1, "Heading must identify exactly one section; use lines for duplicate headings")
            section, *later = headings[named[0]:]
            start = section["line"] - 1
            end = next((heading["line"] - 1 for heading in later if heading["level"] <= section["level"]), len(lines))
        require(0 <= start <= end and (not start or start < len(lines)), "Line range is outside the document")
        selected = "".join(lines[start:end])
        cursor_binding = canonical_hash([binding, sha256(body.encode()), start, end])
        offset = offset_of(args.get("cursor"), cursor_binding, len(selected), "Invalid context read cursor")
        part = selected[offset:offset + args.get("max_chars", 6000)].encode()[:24000].decode(errors="ignore")
        following = offset + len(part)
        complete = following == len(selected)
        return {"document": self.present({
                    **self.summary(row), **observed, "body": part, "start_line": start + selected.count("\n", 0, offset) + 1,
                    "character_offset": offset, "total_lines": len(lines),
                    "headings": [{**heading, "title": heading["title"][:120]} for heading in headings[:25]],
                    "headings_truncated": len(headings) > 25}, row, ctx, uow),
                "next_cursor": None if complete else token({"binding": cursor_binding, "offset": following}), "complete": complete}
