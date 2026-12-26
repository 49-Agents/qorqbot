from __future__ import annotations

from collections import Counter, OrderedDict
from contextlib import contextmanager
from functools import wraps
import json
import logging
import os
from pathlib import Path
import re
import shutil
import threading
import weakref

from qorqut_context import Context
from qorqut_context.engine import initialization_problem
from qorqut_context.git_store import CONFIG_PATH, config_version, published_ref_signature
from qorqut_context.schema import ContextError, attributes as normalize_attributes, pick
from qorqut_context.search import SQLiteIndex, project
from qorqut_operations.contracts import DomainError, plain
from qorqut_operations.near_spelling import near_spellings
from qorqut_system import private_files

from .graph import KINDS, OBJECT_RELATIONSHIPS, PublishedGraph, head
from .paging import Pin, bounded, invalid
from .schemas import (CHANGES_LIMIT, EXPAND_LIMIT, FIND_LIMIT, HISTORY_LIMIT, HOME_LIMIT, MAX_SEARCH_WINDOW,
                      OVERVIEW_EDGES, OVERVIEW_NODES, PERSONAL_HIDDEN, TEXT_LIMIT)

LOGGER = logging.getLogger(__name__)
SNAPSHOT_CACHE = 4
INDEX_CACHE = 2


class _NotReady(Exception):
    """Carries the answer of every read while no published graph can be read."""

    def __init__(self, code, message, status="unavailable"):
        super().__init__(message)
        self.answer = {"status": status, "revision": None, "reason": {"code": code, "message": message}}


def _reports_state(read):
    @wraps(read)
    def answer(*args, **options):
        try:
            return read(*args, **options)
        except _NotReady as error:
            return error.answer
    return answer


def _ready(graph, **answer):
    return {"status": "ready", "revision": graph.revision, **answer}


def _location(value, name):
    if not isinstance(value, (str, os.PathLike)):
        raise ValueError(f"The Context {name} location must be a path")
    path = Path(value)
    if not path.is_absolute() or ".." in path.parts or "\0" in str(path):
        raise ValueError(f"The Context {name} location must be an absolute path without traversal")
    return path


def _reference(value):
    """``(kind or None, id)``."""
    match = re.fullmatch(r"(?:(node|edge|note|source):)?([a-z0-9]{5})", value) if isinstance(value, str) else None
    if match is None:
        raise invalid("ref", "A Context reference is node:ID, edge:ID, note:ID, source:ID or a bare five-character ID")
    return match.groups()


def _locate(graph, ref):
    located = graph.locate(*_reference(ref))
    if located is None:
        raise DomainError("not_found", "No such published Context object at this revision")
    return located


def _filters(attributes):
    try:
        return normalize_attributes(attributes or {})
    except ContextError:
        raise invalid("attributes", "attributes must map names to lists of text, numbers or booleans") from None


def _unreadable(error):
    unsupported = "Unsupported context format" in str(error)
    return _NotReady("unsupported_format" if unsupported else "invalid_repository", "The published Context cannot be read")


def _removed(operation, remove, *args):
    """Only logs a failure, which must not replace the answer of a search; a later release or close tries again."""
    try:
        remove(*args)
    except FileNotFoundError:
        pass
    except OSError as error:
        LOGGER.warning("context_search_cleanup_failed operation=%s type=%s", operation, type(error).__name__)
        return False
    return True


class SharedContextReader:
    """Reads the published commits alone: it takes no writer lock, and writes only its private search indexes."""

    def __init__(self, repository, runtime):
        self._repository, self._runtime = _location(repository, "repository"), _location(runtime, "runtime")
        if self._repository.is_relative_to(self._runtime) or self._runtime.is_relative_to(self._repository):
            raise ValueError("The Context repository and runtime must be separate locations")
        self._context = self._common = self._readable_head = None
        self._known = None  # (signature of the published ref, head) when Git was last asked
        self._lock, self._graphs = threading.Lock(), OrderedDict()
        # Guarded by _index_lock: the indexes by revision and how many searches use each.
        self._index_lock, self._indexes, self._index_users = threading.Lock(), OrderedDict(), Counter()
        self._scratch = None
        self._closed = False

    def close(self):
        with self._lock, self._index_lock:
            self._closed = True
            self._graphs.clear()
            self._prune_indexes()

    # The published repository

    def _check_initialized(self):
        problem = initialization_problem(self._repository)
        if problem:
            raise _NotReady(*problem)

    def _published_head(self):
        repository = self._repository
        if any(os.path.realpath(path) != str(path) for path in (repository, self._runtime)):
            raise _NotReady("path_not_trusted", "The Context location is not a direct, trusted path")
        if not os.path.lexists(repository):
            raise _NotReady("repository_missing", "The shared Context has not been initialized", "not_initialized")
        foreign = _NotReady("not_a_context_repository", "The Context location is not a repository")
        if not os.path.isdir(repository):
            raise foreign
        self._check_initialized()
        try:
            entries = os.listdir(repository)
        except OSError:
            raise _NotReady("repository_unreadable", "The Context repository cannot be read") from None
        if not entries:
            raise _NotReady("repository_empty", "The shared Context has not been initialized", "not_initialized")
        if ".git" not in entries:
            raise foreign
        # Taken before Git runs: a publication meanwhile leaves a signature that no longer matches.
        signature = published_ref_signature(repository)
        known, self._known = self._known, None
        try:
            if self._context is None:
                self._context = Context(repository, self._runtime)
            git = self._context.git
            if signature is not None and known is not None and known[0] == signature:
                published = known[1]
            else:
                top = git.run("rev-parse", "--show-toplevel").decode().strip()
                if os.path.realpath(top) != str(repository):
                    raise ContextError("The repository is that of a parent folder")
                refs = git.run("show-ref", check=False).strip()
                self._check_initialized()  # Setup may have started since the first check.
                if not refs:
                    raise _NotReady("no_published_revision", "The shared Context has no published revision",
                                    "not_initialized")
                published = git.head()
            self._check_binding(git)
            if self._readable_head != published:
                try:
                    config_version(git.run("cat-file", "blob", f"{published}:{CONFIG_PATH}"))
                except ContextError as error:
                    raise _unreadable(error) from None
                self._readable_head = published
        except ContextError:
            raise _NotReady("not_a_context_repository", "The Context location is not a usable repository") from None
        except OSError:
            raise _NotReady("git_unavailable", "Git could not be run for the Context repository") from None
        self._known = signature and (signature, published)
        return published

    def _check_binding(self, git):
        """A repository without the marker is readable; one that names another runtime is another instance's."""
        if self._common is None:
            self._common = git.common_directory()
        marker = self._common / "qorqut-context" / "runtime.json"
        if not os.path.lexists(marker):
            return
        try:
            bound = json.loads(marker.read_bytes())
        except (OSError, ValueError):
            raise _NotReady("runtime_binding_invalid", "The Context runtime binding is unreadable") from None
        if bound != {"runtime_root": str(self._context.runtime)}:
            raise _NotReady("runtime_binding_mismatch", "The Context repository belongs to another runtime")

    def _check_open(self):
        if self._closed:
            raise _NotReady("reader_closed", "The Context reader is closed")

    def _graph(self, pin, origin=None):
        """The graph at the pinned revision, which has to be part of the published history at every call."""
        published = self._published_head()
        revision = pin.revision or published
        if revision != published:
            try:
                self._context.git.run("merge-base", "--is-ancestor", revision, published)
            except ContextError:
                raise invalid(origin or pin.origin, "The pinned revision is not in the published Context history") from None
        with self._lock:
            self._check_open()
            graph = self._graphs.get(revision)
            if graph is None:
                try:
                    graph = PublishedGraph(self._context.snapshot(revision))
                except (ContextError, KeyError, ValueError, TypeError, OSError) as error:
                    raise _unreadable(error) from None
                self._graphs[revision] = graph
                while len(self._graphs) > SNAPSHOT_CACHE:
                    self._graphs.popitem(last=False)
            self._graphs.move_to_end(revision)
            return graph

    @_reports_state
    def status(self) -> dict:
        return {"status": "ready", "revision": self._published_head(), "reason": None}

    # Reads

    @_reports_state
    def home(self, *, limit=None, cursor=None, revision=None) -> dict:
        limit = bounded(limit, "limit", HOME_LIMIT)
        pin = Pin("context_home", {}, cursor, revision)
        graph = self._graph(pin)
        selected, page = pin.page(graph.order, limit, graph.revision)
        totals = graph.totals()
        return _ready(graph, empty=not totals["nodes"] and not totals["edges"], personal_context=graph.owner(),
                      totals=totals, nodes=[graph.home_node(node_id) for node_id in selected], page=page)

    @_reports_state
    def overview(self, *, revision=None) -> dict:
        """Every node and edge in compact form, up to ``OVERVIEW_NODES`` and ``OVERVIEW_EDGES``."""
        graph = self._graph(Pin(revision=revision))
        nodes = graph.order[:OVERVIEW_NODES]
        listed = set(nodes)
        edges = [edge for _, edge in sorted(graph.snapshot.edges.items())
                 if edge["from_id"] in listed and edge["to_id"] in listed]
        return _ready(graph, totals=pick(graph.totals(), "nodes", "edges"),
                      truncated=len(graph.order) > len(nodes) or len(edges) > OVERVIEW_EDGES,
                      nodes=[graph.overview_node(node_id) for node_id in nodes],
                      edges=[graph.overview_edge(edge) for edge in edges[:OVERVIEW_EDGES]])

    @_reports_state
    def personal(self, *, fields=None, revision=None) -> dict:
        """The facts of the owner's record; ``missing`` names the asked fields that it does not hold."""
        graph = self._graph(Pin(revision=revision))
        record = graph.owner() or {"ref": None, "summary": "", "attributes": {}}
        facts = {name: values for name, values in record["attributes"].items() if name not in PERSONAL_HIDDEN}
        known, missing = sorted(facts), []
        if fields:
            wanted = set()
            for name in sorted(set(fields)):
                # Another letter case names a field too when it fits only one.
                alike = [name] if name in facts else [] if name in PERSONAL_HIDDEN else [
                    field for field in facts if field.casefold() == name.casefold()]
                if len(alike) == 1:
                    wanted.update(alike)
                else:
                    missing.append(name)
            facts = {name: values for name, values in facts.items() if name in wanted}
        return _ready(graph, ref=record["ref"], summary=record["summary"], facts=facts, fields=known, missing=missing)

    @_reports_state
    def entity_types(self, *, revision=None) -> dict:
        """How many nodes carry each ``basic_entity_type``, the most common first."""
        graph = self._graph(Pin(revision=revision))
        counts = Counter(str(value) for node in graph.snapshot.nodes.values()
                         for value in node["attributes"].get("basic_entity_type", []))
        return _ready(graph, types=[{"type": name, "count": count} for name, count in
                                    sorted(counts.items(), key=lambda entry: (-entry[1], entry[0]))])

    @_reports_state
    def object(self, ref, *, history_limit=None, history_cursor=None, text_limit=None, text_cursor=None,
               revision=None) -> dict:
        history_limit = bounded(history_limit, "history_limit", HISTORY_LIMIT)
        text_limit = bounded(text_limit, "text_limit", TEXT_LIMIT)
        _, object_id = _reference(ref)
        changes = Pin("context_object", {"id": object_id, "part": "history"}, history_cursor, revision, "history_cursor")
        content = Pin("context_object", {"id": object_id, "part": "content"}, text_cursor, changes.revision, "text_cursor")
        graph = self._graph(content, "revision" if history_cursor is None and text_cursor is None else "cursor")
        kind, _ = _locate(graph, ref)
        events = graph.events(kind, object_id)
        selected, page = changes.page(events, history_limit, graph.revision)
        history = {"total": len(events), "items": graph.history(kind, object_id, selected), "page": page}
        if kind == "source":
            text = graph.source_text(object_id)
            if text is not None:
                part, page = content.page(text, text_limit, graph.revision)
                del page["returned"]
                text = {"text": part, "offset": content.offset, "limit": text_limit, "total_characters": len(text), **page}
            return _ready(graph, history=history, object=graph.source(object_id), content=text,
                          supports=graph.supports(object_id))
        extra = (graph.relationships(object_id, OBJECT_RELATIONSHIPS) if kind == "node"
                 else {"subjects": graph.subjects(object_id)} if kind == "note" else {})
        return _ready(graph, history=history, object=graph.record(kind, object_id),
                      support=graph.support(kind, object_id), **extra)

    def source(self, ref, *, history_limit=None, history_cursor=None, text_limit=None, text_cursor=None,
               revision=None) -> dict:
        result = self.object(ref, history_limit=history_limit, history_cursor=history_cursor, text_limit=text_limit,
                             text_cursor=text_cursor, revision=revision)
        if result["status"] == "ready" and result["object"]["kind"] != "source":
            raise DomainError("not_found", "No such published source at this revision")
        return result

    def history(self, ref, *, limit=None, cursor=None, revision=None) -> dict:
        result = self.object(ref, history_limit=limit, history_cursor=cursor, revision=revision)
        if result["status"] != "ready":
            return result
        return {**pick(result, "status", "revision"), "object": pick(result["object"], "kind", "id", "ref"),
                "history": result["history"]}

    @_reports_state
    def reference(self, ref, *, revision=None) -> dict:
        graph = self._graph(Pin(revision=revision))
        return _ready(graph, **head(*_locate(graph, ref)))

    @_reports_state
    def find(self, query="", *, kind=None, attributes=None, limit=None, cursor=None, revision=None) -> dict:
        """The records that match, the most relevant first; an empty query browses.

        A first page that misses a word also names words spelled like it and, when empty, what the filters left out.
        """
        limit = bounded(limit, "limit", FIND_LIMIT)
        if not isinstance(query, str) or len(query) > 2000:
            raise invalid("query", "query must be text of at most 2000 characters")
        if kind not in (None, *KINDS):
            raise invalid("kind", "kind must be node, edge, note or source")
        filters = _filters(attributes)
        pin = Pin("context_find", {"query": query, "kind": kind, "attributes": plain(filters)}, cursor, revision)
        graph = self._graph(pin)
        with self._searched(graph) as index:
            try:
                hits, match = index.matched(graph.revision, query, kind=kind, attributes=filters or None,
                                            limit=min(pin.offset + limit + 1, MAX_SEARCH_WINDOW))
                missed = cursor is None and match != "browse" and (match == "any" or not hits)
                hints = self._hints(graph, index, query, kind, filters, bool(hits)) if missed else {}
            except (ContextError, OSError) as error:
                raise DomainError("operation_unavailable", "Context search is unavailable", retryable=True) from error
        selected, page = pin.page(hits, limit, graph.revision)
        page["window_exhausted"] = not page["has_more"] and len(hits) >= MAX_SEARCH_WINDOW
        return _ready(graph, query=query, match={"all": "all_words", "any": "any_word"}.get(match, match),
                      items=[graph.entity(hit.kind, hit.id) for hit in selected], **hints, page=page)

    @_reports_state
    def expand(self, ref, *, depth=None, direction=None, limit=None, cursor=None, revision=None) -> dict:
        limit = bounded(limit, "limit", EXPAND_LIMIT)
        depth = bounded(depth, "depth", (1, 3, 1))
        direction = "both" if direction is None else direction
        if direction not in ("out", "in", "both"):
            raise invalid("direction", "direction must be out, in or both")
        pin = Pin("context_expand", {"id": _reference(ref)[1], "depth": depth, "direction": direction}, cursor, revision)
        graph = self._graph(pin)
        kind, node_id = _locate(graph, ref)
        if kind != "node":
            raise invalid("ref", "Expansion starts from a node")
        found = graph.expansion(node_id, depth, direction)
        selected, page = pin.page(found, limit, graph.revision)
        return _ready(graph, origin=graph.entity(kind, node_id), depth=depth, direction=direction, total=len(found),
                      relationships=[graph.relationship(edge_id, via, depth=level) for edge_id, level, via in selected],
                      page=page)

    @_reports_state
    def count_nodes(self, attributes, *, revision=None) -> dict:
        filters = _filters(attributes)
        graph = self._graph(Pin(revision=revision))
        return _ready(graph, count=sum(
            all(member in node["attributes"].get(name, ()) for name, members in filters.items() for member in members)
            for node in graph.snapshot.nodes.values()))

    @_reports_state
    def changes(self, *, ref=None, limit=None, cursor=None, revision=None) -> dict:
        limit = bounded(limit, "limit", CHANGES_LIMIT)
        pin = Pin("context_changes", {"id": None if ref is None else _reference(ref)[1]}, cursor, revision)
        graph = self._graph(pin)
        events = graph.events(*(() if ref is None else _locate(graph, ref)))
        selected, page = pin.page(events, limit, graph.revision)
        return _ready(graph, total=len(events), items=[graph.change_event(event) for event in selected], page=page)

    # Search

    @staticmethod
    def _hints(graph, index, query, kind, filters, found):
        hints, absent = {}, index.absent(graph.revision, query)
        near = near_spellings(" ".join(absent), graph.titled(kind)) if absent else None
        if near is not None:
            hints["near_spellings"] = near
        unfiltered = {"attributes": {}} if filters else {}
        lifted = [("attributes", unfiltered)] if filters else []
        lifted += [("kind", {"kind": other, **unfiltered}) for other in KINDS if kind and other != kind]
        left_out = []
        for why, change in () if found else lifted:
            hits, _ = index.matched(graph.revision, query, kind=change.get("kind", kind), limit=MAX_SEARCH_WINDOW)
            if hits:
                left_out.append({"why": why, "matches": len(hits), "with": change})
        return {**hints, "left_out": left_out} if left_out else hints

    @contextmanager
    def _searched(self, graph):
        """The search index of the graph, which stays on disk until every search that uses it is done."""
        revision = graph.revision
        with self._index_lock:
            self._check_open()
            if revision not in self._indexes:
                self._indexes[revision] = self._built_index(graph)
            self._indexes.move_to_end(revision)
            self._index_users[revision] += 1
            index = self._indexes[revision]
        try:
            yield index
        finally:
            with self._index_lock:
                self._index_users[revision] -= 1
                if not self._index_users[revision]:
                    del self._index_users[revision]
                    self._prune_indexes()

    def _built_index(self, graph):
        if self._scratch is None:
            self._scratch = Path(private_files.make_temporary_folder(prefix="qorqut-shared-context-"))
            weakref.finalize(self, shutil.rmtree, str(self._scratch), True)
        index = SQLiteIndex(self._scratch / f"{graph.revision}.sqlite3")
        try:
            index.rebuild(graph.revision, project(graph.snapshot))
        except (ContextError, KeyError, ValueError, OSError):
            raise _NotReady("search_unavailable", "The published Context cannot be indexed") from None
        return index

    def _prune_indexes(self):
        """Needs _index_lock. Removes the older indexes that no search uses; once closed, all of them."""
        if self._closed:
            self._indexes.clear()
            if self._scratch and not self._index_users and _removed("rmtree", shutil.rmtree, self._scratch):
                self._scratch = None
            return
        for revision in list(self._indexes)[:-INDEX_CACHE]:
            if revision not in self._index_users and _removed("unlink", self._indexes[revision].path.unlink):
                del self._indexes[revision]
