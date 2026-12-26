import json

from qorqut.domains.timeline import GET_SCHEMA, LINKS_LIMIT, TASK_CARDS, VISIBLE_APPROVAL
from qorqut_operations.application import OperationDescriptor
from qorqut_operations.contracts import DomainError
from qorqut_operations.signoffs.sources import BRIEF_SUBMIT
from qorqut_operations.timeline import state as timeline_state

VIEW_DESCRIPTION = (
    "Owner dashboard read of the timeline of a Task or a Project: item names it as in timeline_get. Returns the title, "
    "the state (goal, decisions, facts, progress, open questions: the pending question Signoffs asked about the item) and, with "
    "history true, every entry oldest first with removed ones marked, the owner's quoted words, and the item's subtasks, "
    "approvals and reports as links. With newest true as well, the first page holds the newest entries and next_cursor leads to "
    "older ones; each page stays oldest first. Changes nothing.")
VIEW_SCHEMA = {**GET_SCHEMA, "properties": {**GET_SCHEMA["properties"], "newest": {"type": "boolean"}}}
# SQL over ``signoffs s``: a pending question for the owner, not a draft to review or a report to read.
ASKS = ("s.category='input_request' AND s.state='pending' AND s.superseded_by_id IS NULL "
        "AND json_extract(s.preview_json,'$.input.kind') IN ('question','request','browser_action')")


class TimelineOwner:
    def __init__(self, runtime):
        self.runtime, self.app = runtime, runtime.application

    def register(self):
        self.runtime.registry.register(OperationDescriptor(
            "timeline_view", VIEW_SCHEMA, description=VIEW_DESCRIPTION, read=lambda c, a, o, u: self.view(c, a["item"], u, a),
            supports_signoff=False, effect_kind="read", owner_only=True, exposure=frozenset({"dashboard"}),
            scope_kinds=frozenset({"global"}), global_capability="read_global_context", resolve_namespace=lambda ctx, args: "global"))
        self.app.timeline_owner = self
        return self

    @staticmethod
    def asks(item, uow, *, briefs=()):
        """The pending question Signoffs asked about the item, blocking ones first, shaped as timeline questions."""
        linked = ("EXISTS (SELECT 1 FROM signoff_source_links l WHERE l.signoff_id=s.id "
                  "AND l.source_type=? AND l.source_id=? AND l.source_project_id IS ?)")
        parameters = (item["type"], item["id"], item["project_id"])
        if item["type"] == "task":
            linked, parameters = f"s.id IN ({TASK_CARDS})", (item["project_id"], item["id"], item["id"])
        rows = uow.connection.execute(
            "SELECT s.id, json_extract(s.preview_json,'$.title') AS text, s.created_at, COALESCE(a.blocking,0) AS blocking "
            f"FROM signoffs s LEFT JOIN signoff_attention a ON a.signoff_id=s.id WHERE {ASKS} AND {VISIBLE_APPROVAL} "
            f"AND {linked} ORDER BY blocking DESC, s.created_at, s.id LIMIT ?",
            (BRIEF_SUBMIT, json.dumps(briefs), *parameters, LINKS_LIMIT)).fetchall()
        return [{"id": row["id"], "signoff_id": row["id"], "text": row["text"] or "", "blocking": bool(row["blocking"]),
                 "raised_by": "coordinator", "created_at": row["created_at"]} for row in rows]

    def view(self, ctx, item, uow, args=None):
        args, timeline = args or {}, self.runtime.timeline
        if args.get("newest") and not args.get("history"):
            raise DomainError("validation_error", "newest is only for history true")
        title = timeline.readable(ctx, item, uow)
        held = timeline_state.state(uow.connection, item)
        briefs = timeline.visible_briefs(ctx, item, uow)
        held = {**held, "questions": self.asks(item, uow, briefs=briefs) + list(held["questions"])}
        result = {"item": held["item"], "title": title, "revision": held["revision"], "state": held,
                  "further": timeline.further_reading(item, uow, briefs=briefs)}
        return result | timeline.history_page(ctx, item, uow, args, briefs) if args.get("history") else result
