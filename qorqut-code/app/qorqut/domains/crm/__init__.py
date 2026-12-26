import base64
import json

from qorqut_agentic.behavior.tool_help import text as instruction_text
from qorqut_operations.application import OperationDescriptor
from qorqut_operations.application.plans import IDENTITY, schema, timestamp, utc_clock
from qorqut_operations.contracts import DomainError, canonical_bytes, canonical_hash
from qorqut_operations.tasks import links as task_links
from qorqut_operations.tasks.history import ABSENT
from qorqut_operations.tasks.lookup import LOCATED
from qorqut_operations.tasks.relocation import scope_of
from qorqut_operations.tasks.scope import task_context, task_namespace

from .sources import Row, Sources, Target, instant, newest

__all__ = ["ACTIVITY_LIST", "CRMActivityOperations"]

ACTIVITY_LIST = "crm_activity_list"
WINDOW = 100  # items per page of the Domain's local activity
BATCH = 200
LINKED_BY = """SELECT t.rowid AS position,t.project_id,t.id FROM tasks t WHERE t.rowid>? AND EXISTS (
    SELECT 1 FROM json_each(t.fields_json, '$."$task_links"') edge
    WHERE json_extract(edge.value,'$.project_id') IS ? AND json_extract(edge.value,'$.task_id')=?) ORDER BY t.rowid LIMIT ?"""
RELATED = """SELECT rowid AS position,from_type,from_id,to_type,to_id FROM relationships WHERE rowid>? AND project_id IS ?
    AND role IN ('concerns','related_to') AND ((from_type='task' AND from_id=?) OR (to_type='task' AND to_id=?))
    ORDER BY rowid LIMIT ?"""
CITED = """SELECT rowid AS position,refs_json,reference_namespace FROM thread_messages WHERE rowid>? AND project_id IS ?
    AND item_type='task' AND item_id=? AND kind='comment' AND refs_json<>'[]' ORDER BY rowid LIMIT ?"""


class CRMActivityOperations:
    """One record's own activity merged with that of the sources it directly links to, in ``(instant, event id)`` order.

    Every page opens each source anew with the caller's authority; one that cannot be read is left out silently."""

    def __init__(self, application, crm, tasks, items, signoffs, *, clock=utc_clock):
        self.application, self.crm, self.tasks, self.clock = application, crm, tasks, clock
        self.sources = Sources(application, items, tasks, signoffs)

    def register(self, registry=None):
        (registry or self.application.registry).register(OperationDescriptor(
            ACTIVITY_LIST, schema({
                "scope": {"enum": ["project", "global"]}, "task_id": IDENTITY,
                "include_linked": {"type": "boolean", "description": instruction_text(
                    "activity-also-merge-the-events-of-sources-this-record")},
                "cursor": {"type": "string", "maxLength": 2000},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100}}, ("task_id",)),
            effect_kind="read", supports_signoff=False, scope_kinds=frozenset({"project", "global"}),
            global_capability="read_global_context", resolve_namespace=task_namespace, locate_scope=self.tasks.lookup,
            description=instruction_text("activity-one-record-s-activity-newest-first-its-own") + LOCATED,
            read=lambda ctx, args, options, uow: self.read(ctx, args, uow)))
        self.application.crm_activity = self
        return self

    def read(self, ctx, args, uow):
        ctx, task_id = task_context(ctx, args, uow), args["task_id"]
        record_ref = {"type": "task", "id": task_id, "project_id": ctx.project_id}
        self.crm.resolve_record(ctx, record_ref, uow)
        linked, limit = args.get("include_linked", True), min(args.get("limit", 50), 100)
        binding = canonical_hash({"operation": ACTIVITY_LIST, "principal": ctx.principal_id, "project_id": ctx.project_id,
                                  "task_id": task_id, "include_linked": linked})
        candidates = self.candidates(ctx, task_id, uow) if linked else []
        fingerprint = canonical_hash([target.key for target in candidates])[:32]
        resume = self.decode(args.get("cursor"), binding, fingerprint) or {}
        as_of = resume["a"] if resume else timestamp(self.clock)
        position = tuple(resume.get("k") or ()) or None
        local, idle = self.local_stream(ctx, task_id, uow, as_of, resume.get("l"), position, limit + 1)
        best = self.linked_top(ctx, candidates, uow, as_of, position, limit + 1)
        merged = sorted([*local, *((row, None) for row in best)], key=lambda pair: pair[0].key, reverse=True)
        chosen, cursor = merged[:limit], None
        if len(merged) > limit:
            state = next((after for _, after in reversed(chosen) if after is not None), idle)
            cursor = self.encode({"v": 1, "b": binding, "f": fingerprint, "a": as_of, "k": list(chosen[-1][0].key), "l": state})
        return {"record_ref": record_ref, "items": [row.event for row, _ in chosen], "next_cursor": cursor, "as_of": as_of}

    def local_stream(self, ctx, task_id, uow, as_of, state, position, need):
        """``(row, state after it)`` pairs older than ``position``, and the state to keep when none of them is emitted.

        A state is ``{"t": Domain cursor of the window to read next, or None}`` or ``{"done": True}``. Resuming cuts at the
        position, not at a count, so an event that became unreadable hides no other one."""
        if state and state.get("done"):
            return [], {"done": True}
        token = (state or {}).get("t") or None
        found, last, idle = [], None, None
        while True:
            window = {"limit": WINDOW, "as_of": as_of, **({"cursor": token} if token else {})}
            page = self.crm.local_activity(ctx, task_id, window, uow)
            rows = newest((Row((instant(item["occurred_at"]), item["id"]), item) for item in page["items"]), None, None)
            if rows:
                if last is not None and rows[0].key >= last:
                    raise DomainError("internal_error", "The Domain's activity stream is not ordered by time and event id")
                last = rows[-1].key
            here, token = {"t": token}, page["next_cursor"]
            eligible = newest(rows, position, None)
            if eligible:
                idle = idle or here
                found += [(row, here) for row in eligible[:-1]]
                found.append((eligible[-1], {"t": token} if token else {"done": True}))
            if len(found) >= need or not token:
                return found[:need], idle or {"done": True}

    def linked_top(self, ctx, candidates, uow, as_of, position, need):
        best = []
        for target in candidates:
            opened = self.sources.open(ctx, target, uow)
            if opened is not None:
                best += self.sources.rows(target, opened, uow, as_of, position, need)
                if len(best) > need:
                    best = newest(best, None, need)
        return best

    def candidates(self, ctx, task_id, uow):
        """Every direct link as a Target, sorted by key and before any authorization: the set a cursor is bound to."""
        scope, found, located = ctx.project_id, {}, {}

        def add(kind, project_id, identity):
            if (kind, project_id, identity) != ("task", scope, task_id):
                target = Target(kind, project_id, identity)
                found[target.key] = target

        for link in task_links.stored(uow.repository("tasks", project_id=scope).get(task_id, required=True)):
            add("task", link["project_id"], link["task_id"])
        for other in self.batches(uow, LINKED_BY, (scope, task_id)):
            add("task", other["project_id"], other["id"])
        for edge in self.batches(uow, RELATED, (scope, task_id, task_id)):
            end = "to" if (edge["from_type"], edge["from_id"]) == ("task", task_id) else "from"
            self.add_reference(uow, scope, edge[f"{end}_type"], edge[f"{end}_id"], add)
        for message in self.batches(uow, CITED, (scope, task_id)):
            # References are relative to the scope the comment was written in, which stays pinned once its Task moves.
            valid, origin = True, scope
            if message["reference_namespace"] is not None:
                valid, origin = scope_of(message["reference_namespace"])
            for item in json.loads(message["refs_json"]) if valid else ():
                if not isinstance(item, dict) or not isinstance(item.get("id"), str):
                    continue
                kind, identity = item.get("type"), item["id"]
                if kind == "task":
                    if (origin, identity) not in located:
                        located[origin, identity] = self.tasks.history.target(ctx, identity, uow, origin)
                    if located[origin, identity] is not ABSENT:
                        add("task", located[origin, identity], identity)
                elif kind in ("signoff", "material"):
                    self.add_reference(uow, origin, kind, identity, add)
        return [found[key] for key in sorted(found)]

    @staticmethod
    def batches(uow, sql, parameters):
        """Every row of ``sql``, which binds ``rowid>?`` first and ``LIMIT ?`` last and selects rowid as ``position``."""
        after, rows = 0, None
        while rows is None or len(rows) == BATCH:
            rows = uow.connection.execute(sql, (after, *parameters, BATCH)).fetchall()
            yield from rows
            after = rows[-1]["position"] if rows else after

    @staticmethod
    def add_reference(uow, scope, kind, identity, add):
        owner = {"signoff": "SELECT review_project_id FROM signoffs WHERE id=?",
                 "action": "SELECT project_id FROM action_logs WHERE id=?"}.get(kind)
        if owner:
            row = uow.connection.execute(owner, (identity,)).fetchone()
            if row is not None:
                add(kind, row[0], identity)
        elif kind in ("task", "material"):
            add(kind, scope, identity)

    @staticmethod
    def encode(payload):
        return base64.urlsafe_b64encode(canonical_bytes(payload)).decode("ascii")

    @staticmethod
    def decode(cursor, binding, fingerprint):
        """The resumed position, None without a cursor. Fields: version, binding, fingerprint, as_of, last key, local state."""
        if not cursor:
            return None
        invalid = DomainError("validation_error", "Invalid or differently scoped activity cursor")
        try:
            decoded = json.loads(base64.urlsafe_b64decode(cursor.encode("ascii")))
            valid = (isinstance(decoded, dict) and set(decoded) <= set("vbfakl")
                     and decoded.get("v") == 1 and decoded.get("b") == binding
                     and isinstance(decoded.get("f"), str) and isinstance(decoded.get("a"), str)
                     and _is_position(decoded.get("k")) and _is_state(decoded.get("l")) and instant(decoded["a"]))
        except (ValueError, TypeError, KeyError, AttributeError) as exc:
            raise invalid from exc
        if not valid:
            raise invalid
        if decoded["f"] != fingerprint:
            raise DomainError("revision_conflict", "The record's links changed while paging; start the activity listing again")
        return decoded


def _is_position(value):
    return value is None or isinstance(value, list) and len(value) == 2 and all(isinstance(part, str) for part in value)


def _is_state(value):
    if value is None or value == {"done": True}:
        return True
    return isinstance(value, dict) and set(value) == {"t"} and (
        value["t"] is None or isinstance(value["t"], str) and len(value["t"]) <= 4000)
