import base64
import json

from qorqut_agentic.behavior.tool_help import text as instruction_text
from qorqut_operations.application import OperationDescriptor
from qorqut_operations.application.plans import IDENTITY, page, schema
from qorqut_operations.contracts import DomainError, canonical_bytes, canonical_hash, plain
from qorqut_operations.storage.repositories import decode_row

from . import legacy
from .analysis import BUCKETS, SCOPES, TAGS
from .scope import SCOPE, located
from .shared import STATES, reasoning_projection

PAGE_ROWS = 20  # sources or history events
TRAVERSAL_STEPS = 100
DIRECT_RESPONSE_BYTES = 32000
CHUNK_CHARS = 6000
AGENDA_RESPONSE_BYTES = 48000
AGENDA_MAX_CANDIDATES = 20000
VERSION = 2  # of every cursor
STALE = "This review cursor is invalid, stale or belongs to another selection; restart the review page"


def _stale(message=STALE):
    return DomainError("validation_error", message)


def _encode(value):
    return base64.urlsafe_b64encode(canonical_bytes(value)).decode("ascii")


def _decode(cursor, valid, message=STALE):
    try:
        value = json.loads(base64.urlsafe_b64decode(cursor.encode("ascii")))
        if not valid(value):
            raise ValueError
        return value
    except (ValueError, TypeError, KeyError, AttributeError) as exc:
        raise _stale(message) from exc


def _signature(binding, position, boundary):
    """Detects an edited cursor; it is no secret and grants nothing."""
    return canonical_hash([binding, position, boundary])


def _collection_cursor(kind, binding, boundary=None, **position):
    position = {"path": [], "offset": 0, "child": 0, "available": 0, "missing": 0, "gaps": 0, **position}
    return _encode({"kind": kind, "version": VERSION, "binding": binding, "position": position, "boundary": boundary,
                    "signature": _signature(binding, position, boundary)})


def _collection_position(cursor, kind, binding):
    """``(position, boundary)`` of a cursor issued for this very collection."""
    def natural(value):
        return type(value) is int and value >= 0

    def valid(value):
        position, after = value["position"], value["position"].get("after")
        return (value["kind"] == kind and value["version"] == VERSION and value["binding"] == binding
                and value["signature"] == _signature(binding, position, value.get("boundary"))
                and all(natural(position[name]) for name in ("offset", "child", "available", "missing", "gaps"))
                and isinstance(position["path"], list) and all(map(natural, position["path"]))
                and (after is None or isinstance(after, list) and len(after) == 2 and all(isinstance(part, str) for part in after)))

    value = _decode(cursor, valid)
    return value["position"], value.get("boundary")


def _content_cursor(binding, offset):
    return _encode({"kind": "content", "version": VERSION, "binding": binding, "offset": offset})


class _Frame:
    """One candidate of the depth-first walk through a learning and the earlier ones it replaced: first its stored references,
    then its reconciliations. ``index`` is its place among its parent's reconciliations."""

    def __init__(self, candidate, index=0):
        evidence = candidate.get("evidence")
        self.run, self.index, self.offset, self.child = candidate.get("run"), index, 0, 0
        self.entries = ([] if evidence is None else [evidence]) + (candidate.get("evidence_more") or [])
        self.relations = candidate.get("reconciliations") or []

    def reference(self, index):
        """``(run, session)``; None for an entry without any reference, False for one that is incomplete."""
        entry = self.entries[index]
        if entry is None or entry == {}:
            return None
        run, session = (entry.get("run") or self.run, entry.get("session")) if isinstance(entry, dict) else (None, None)
        return bool(run and session) and (run, session)

    def earlier(self, index):
        relation = self.relations[index] if index < len(self.relations) else None
        earlier = relation.get("earlier") if isinstance(relation, dict) else None
        return _Frame(earlier, index) if isinstance(earlier, dict) else None


def agenda(ctx, args, options, uow):
    """The review agenda of the caller's scopes: unfiled candidates that no other replaced, factual ones unless ``bucket`` asks."""
    projects = [ctx.project_id] if ctx.project_id else sorted(ctx.allowed_project_ids)
    include_global = not ctx.project_id and "read_global_context" in ctx.global_capabilities
    states, filters = args.get("states", ["open"]), {"bucket": "context", **{
        key: args[key] for key in ("tag", "scope", "bucket") if key in args}}
    fields = {key: f"COALESCE(json_extract(d.changes_json,'$.{key}'),json_extract(c.candidate_json,'$.{key}'))"
              for key in ("bucket", "tag", "scope", "text")}
    fields["text"] = f"substr({fields['text']},1,600)"
    values = [dict(row) for row in uow.connection.execute(
        "SELECT * FROM (SELECT c.id,c.project_id,c.revision,COALESCE(c.work_state,d.state,'open') AS state,"
        "substr(c.agent_note,1,300) AS agent_note,c.filing_json<>'{}' AS filed,"
        "json_extract(c.candidate_json,'$.reconciled_into') IS NOT NULL AS reconciled,"
        f"{','.join(f'{value} AS {key}' for key, value in fields.items())} FROM learning_candidates c "
        "LEFT JOIN learning_decisions d ON d.project_id IS c.project_id AND d.candidate_id=c.id "
        f"WHERE (c.project_id IN ({','.join('?' * len(projects))}){' OR c.project_id IS NULL' if include_global else ''})) "
        f"WHERE state IN ({','.join('?' * len(states))}) AND filed=0 AND reconciled=0"
        f"{''.join(f' AND {key}=?' for key in filters)} LIMIT ?",
        [*projects, *states, *filters.values(), AGENDA_MAX_CANDIDATES + 1])]
    if len(values) > AGENDA_MAX_CANDIDATES:
        raise DomainError("result_too_large", "Narrow the learning agenda by project, state, tag or scope")

    def first(limit):
        # The binding holds the whole authorized scope, so that a revoked project ends a cursor.
        return page(values, {**args, "_factual": "context-only-v2", "limit": limit}, [projects, include_global], "learnings_review_list",
                    key=lambda item: (item["project_id"] or "", item["id"]), reverse=False)

    selected, cursor = first(min(args.get("limit", 20), 50))
    size = count = 0
    for item in selected:
        size += len(canonical_bytes(item))
        if count and size > AGENDA_RESPONSE_BYTES:
            selected, cursor = first(count)
            break
        count += 1
    return {"items": selected, "counts": {state: sum(item["state"] == state for item in values) for state in states},
            "next_cursor": cursor}


class LearningReview:
    """Reads one learning with its frozen evidence and its append-only history, two collections with a cursor each. A page too
    large for one answer is read in chunks by ``content_cursor``."""

    @staticmethod
    def stored(uow, ctx, learning_id, required=True):
        """``(candidate row, decision row or None)``."""
        row = uow.repository("learning_candidates", project_id=ctx.project_id).get(learning_id, required=required)
        return row, uow.repository("learning_decisions", project_id=ctx.project_id).get(learning_id) if row else None

    def review_get(self, ctx, args, options, uow):
        row, decision = self.stored(uow, ctx, args["learning_id"])
        bundle = self.page(uow, ctx, row, decision, self.item(row, decision), args.get("evidence_cursor"), args.get("history_cursor"))
        raw, answer = canonical_bytes(bundle), {"learning_id": row["id"], "revision": row["revision"]}
        text = raw.decode()
        capture = canonical_hash([ctx.project_id, row["id"], row["revision"], text])
        if cursor := args.get("content_cursor"):
            start = _decode(cursor, lambda value: (
                value["kind"] == "content" and value["version"] == VERSION and value["binding"] == capture
                and type(value["offset"]) is int and 0 <= value["offset"] < len(text)),
                "Review content cursor is invalid, stale or from another page selection")["offset"]
            end = min(start + CHUNK_CHARS, len(text))
            return {**answer, "content": text[start:end], "encoding": "json", "complete": end == len(text),
                    "next_content_cursor": _content_cursor(capture, end) if end < len(text) else None}
        if len(raw) <= DIRECT_RESPONSE_BYTES:
            return {**bundle, "complete": True, "next_content_cursor": None}
        return {**answer, "complete": False, "next_content_cursor": _content_cursor(capture, 0)}

    def page(self, uow, ctx, row, decision, item, evidence_cursor, history_cursor):
        """The next page of each collection a cursor is given for; the first page of both without any cursor."""
        cursors = {"evidence": evidence_cursor, "history": history_cursor}
        wanted = [name for name, cursor in cursors.items() if cursor is not None] or list(cursors)
        bundle = {
            "item": item, "source_kind": "frozen_extraction_cores", "original_transcripts_included": False,
            "read_only": legacy.is_procedural(item), "page_collections": wanted, "sources": [], "history": [],
            "next_evidence_cursor": None, "next_history_cursor": None, "evidence_complete": False, "history_complete": False,
            "references_complete": False, "evidence_status": "partial"}
        for name, read, keys in (
                ("evidence", lambda: self.evidence_page(uow, ctx, row, decision, item, evidence_cursor),
                 ("sources", "next_evidence_cursor", "evidence_complete", "references_complete", "evidence_status")),
                ("history", lambda: self.history_page(uow, ctx, row, decision, history_cursor),
                 ("history", "next_history_cursor", "history_complete"))):
            if name in wanted:
                bundle.update(zip(keys, read()))
        return {**bundle, **reasoning_projection(uow, ctx.project_id, item)}

    @staticmethod
    def binding(ctx, row, decision, kind):
        """What a collection cursor belongs to; any change to the candidate or its decision ends the cursor."""
        decision = decision or {}
        return canonical_hash({
            "version": VERSION, "kind": kind, "project_id": ctx.project_id, "candidate_id": row["id"],
            "candidate_revision": row["revision"], "decision_revision": decision.get("revision"), "decision_state": decision.get("state"),
            "decision_changes": canonical_hash(plain(decision["changes_json"])) if decision else None,
            "graph": canonical_hash(plain(row["candidate_json"]))})

    def evidence_page(self, uow, ctx, row, decision, item, cursor):
        """``(sources, next cursor, complete, every reference resolvable, status)``."""
        binding, frames, position = self.binding(ctx, row, decision, "evidence"), [_Frame(item)], {}
        if cursor is not None:
            position, _ = _collection_position(cursor, "evidence", binding)
            for index in position["path"]:
                parent, frame = frames[-1], frames[-1].earlier(index)
                if frame is None:
                    raise _stale()
                parent.offset, parent.child = len(parent.entries), index + 1
                frames.append(frame)
            last = frames[-1]
            last.offset, last.child = position["offset"], position["child"]
            if last.offset > len(last.entries) or last.child > len(last.relations):
                raise _stale()
        found = {name: position.get(name, 0) for name in ("available", "missing", "gaps")}
        sources, seen, cores, steps = [], set(), {}, 0
        while steps < TRAVERSAL_STEPS and len(sources) < PAGE_ROWS:
            frame, steps = frames[-1], steps + 1
            if frame.offset < len(frame.entries):
                reference = frame.reference(frame.offset)
                frame.offset += 1
                if reference is False:
                    found["gaps"] += 1
                elif reference and reference not in seen:
                    seen.add(reference)
                    core = self.core(uow, ctx, *reference, cores)
                    status = "missing" if core is None else "available"
                    found[status] += 1
                    sources.append({"run": reference[0], "session": reference[1], "status": status, "core": core})
            elif frame.child < len(frame.relations):
                child = frame.earlier(frame.child)
                frame.child += 1
                if child is None:
                    found["gaps"] += 1
                else:
                    frames.append(child)
            elif len(frames) > 1:
                frames.pop()
            else:
                return sources, None, True, not found["gaps"], self.status(found["available"], found["missing"], complete=True)
        last = frames[-1]
        following = _collection_cursor("evidence", binding, path=[frame.index for frame in frames[1:]], offset=last.offset,
                                       child=last.child, **found)
        return sources, following, False, False, self.status(found["available"], found["missing"], complete=False)

    @staticmethod
    def status(available, missing, *, complete):
        return "partial" if not complete or available and missing else "available" if available else "missing"

    def core(self, uow, ctx, run, session, cores):
        """The saved transcript core of one reference, from the caller's own scope; ``cores`` caches the runs read."""
        if run not in cores:
            stored = uow.repository("learning_runs", project_id=ctx.project_id).get(run)
            cores[run] = stored["result_json"].get("cores") if stored else None
        return (cores[run] or {}).get(session)

    def history_metadata(self, uow, ctx, candidate_id):
        """``(row count, [created_at, id] of the last row or None)``: it changes whenever the history does."""
        where, scope = "FROM learning_history WHERE project_id IS ? AND candidate_id = ?", (ctx.project_id, candidate_id)
        total, = uow.connection.execute(f"SELECT COUNT(*) {where}", scope).fetchone()
        last = uow.connection.execute(f"SELECT created_at, id {where} ORDER BY created_at DESC, id DESC LIMIT 1", scope).fetchone()
        return total, list(last) if last else None

    def history_page(self, uow, ctx, row, decision, cursor):
        """``(events oldest first, next cursor, complete)``; the snapshots are whole, whatever their size."""
        binding = self.binding(ctx, row, decision, "history")
        boundary, after = canonical_hash(list(self.history_metadata(uow, ctx, row["id"]))), None
        if cursor is not None:
            position, issued = _collection_position(cursor, "history", binding)
            if issued != boundary:
                raise _stale("The append-only history changed after this cursor was issued; restart the review page")
            after = position.get("after")
        found = uow.connection.execute(
            f"SELECT * FROM learning_history WHERE project_id IS ? AND candidate_id = ?{' AND (created_at, id) > (?, ?)' if after else ''} "
            "ORDER BY created_at, id LIMIT ?", (ctx.project_id, row["id"], *(after or ()), PAGE_ROWS + 1)).fetchall()
        events, more = [decode_row(event) for event in found[:PAGE_ROWS]], len(found) > PAGE_ROWS
        last = found[:PAGE_ROWS][-1] if more else None
        return events, _collection_cursor("history", binding, boundary, after=[last["created_at"], last["id"]]) if more else None, not more

    def register_review(self, lookup):
        def cursor(maximum, *help_text):
            return {"type": "string", "maxLength": maximum, **{"description": instruction_text(name) for name in help_text}}

        self.app.registry.register(OperationDescriptor(
            "learnings_review_list", schema({
                "limit": {"type": "integer", "minimum": 1, "maximum": 200}, "cursor": cursor(2000),
                "states": {"type": "array", "minItems": 1, "maxItems": 6, "uniqueItems": True, "items": {"enum": list(STATES)}},
                "bucket": {"enum": list(BUCKETS)}, "tag": {"enum": list(TAGS)}, "scope": {"enum": list(SCOPES)}}),
            effect_kind="read", supports_signoff=False, scope_kinds={"project", "agent_workspace", "global"},
            global_capability="read_global_context", read=agenda,
            resolve_namespace=lambda ctx, args: (f"project:{ctx.project_id}" if ctx.project_id
                                                 else f"agent:{ctx.agent_id}" if ctx.agent_id else "global"),
            description=instruction_text("review-read-the-compact-factual-context-review-agenda-across")))
        self.app.registry.register(OperationDescriptor(
            "learnings_review_get", schema({
                "learning_id": IDENTITY,
                "content_cursor": cursor(2000, "review-byte-continuation-of-the-exact-selected-page-repeat"),
                "evidence_cursor": cursor(4000, "review-continue-the-frozen-evidence-collection-at-this-position"),
                "history_cursor": cursor(4000, "review-continue-the-append-only-history-collection-at-this")}, ("learning_id",)),
            **SCOPE, effect_kind="read", supports_signoff=False, read=self.review_get,
            **located(lookup, instruction_text("review-read-one-retained-learning-candidate-with-its-owner"))))
