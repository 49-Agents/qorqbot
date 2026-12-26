"""The discussion of a Table, of either kind, and what it tells of the changes to the entries of a CRM. Such a development names the Task
only by its reference, which each reader sees with its own rights."""

from __future__ import annotations

from qorqut_operations.application.plans import PlanBuilder, apply_records, ref, require_revision, timestamp
from qorqut_operations.contracts import plain
from qorqut_operations.conversations import participants
from qorqut_operations.discussion.events import emit_event
from qorqut_operations.discussion.follows import ThreadItem, auto_follow, can_follow, drop_legacy_subscription, follow_state, followers, plan_follow
from qorqut_operations.discussion.threads import attach_event, message_view, plan_comment, read_messages, system_entry
from qorqut_operations.errors import require
from qorqut_operations.tables.operations import table_context, table_namespace
from qorqut_operations.team_channel import reject_owner_team_write
from .access import Reader, record_ref

MEMBERSHIP = "crm_membership"


class Threads:
    def __init__(self, crm):
        self.crm = crm

    def _opened(self, ctx, args, uow):
        """The caller in the scope of the Table, the Table and its discussion."""
        ctx = table_context(ctx, args, uow)
        table = self.crm.tables.table(ctx, args["table_id"], uow)
        return ctx, table, ThreadItem(ctx.project_id, "table", table["id"])

    def _builder(self, ctx, operation, args, title, table):
        builder = PlanBuilder(ctx, operation, args, title, clock=self.crm.clock)
        builder.expect(ref("data_tables", table["id"], ctx.project_id), table)
        return builder

    @staticmethod
    def _for_reader(message, reader):
        change = message.get("change") or {}
        if change.get("kind") != MEMBERSHIP:
            return message
        task = reader.task(change["record"]["project_id"], change["record"]["id"])
        return {**message, "change": {**change, "record_label": task["title"]} if task else {
            "kind": MEMBERSHIP, "entry_id": change["entry_id"], "operation": change["operation"], "unavailable": True}}

    def read(self, ctx, args, uow):
        ctx, table, item = self._opened(ctx, args, uow)
        page = read_messages(uow, item, args, "tables_thread_get", ctx.principal_id, resolve_refs=self.crm.tasks.message_refs(ctx, uow))
        reader, state = Reader(self.crm, ctx, uow), follow_state(uow, item, ctx.principal_id)
        return {"thread_id": page["thread_id"], "table_id": table["id"],
                "participants": participants(uow, {table["created_by"], *(message["created_by"] for message in page["messages"])}),
                "messages": [self._for_reader(message, reader) for message in page["messages"]], "next_cursor": page["next_cursor"],
                "follow": state, "following": state["following"], "follow_reason": state["reason"]}

    def prepare_comment(self, ctx, args, options, uow):
        ctx, table, item = self._opened(ctx, args, uow)
        if options.expected_revision is not None:
            require_revision(table, options.expected_revision)
        builder = self._builder(ctx, "tables_comment", args, "Comment on table", table)
        plan_comment(ctx, uow, builder, item, note=args["text"], summary=args.get("summary"), refs=args.get("note_refs", []),
                     relay=args.get("relay"), resolve=lambda refs: self.crm.tasks.note_refs(ctx, refs, uow, builder),
                     guard=lambda: reject_owner_team_write(ctx, uow, "tables_comment"))
        builder.effects.append("Adds a message to the table's shared discussion; the table's data and revision are unchanged. "
                               "An archived table can still be discussed.")
        return builder.build()

    def _check_comment(self, ctx, args, uow):
        """The Table and the references of the comment as they are now, for this caller."""
        ctx, table, _ = self._opened(ctx, args, uow)
        self.crm.tasks.note_refs(ctx, args.get("note_refs", ()), uow, strict=True)
        return table

    def validate_comment(self, ctx, plan, uow):
        self.crm.tables.validate_scope(ctx, plan, uow)
        table = self._check_comment(ctx, plan.arguments, uow)
        require(all((change.values["item_type"], change.values["item_id"]) == ("table", table["id"]) for change in plan.changes
                    if change.resource.resource_type == "thread_messages"),
                "The comment must belong to the table the request names", "invalid_plan")

    def validate_replay(self, operation, ctx, args, saved, uow):
        if saved.status != "ok":
            return
        scoped = table_context(ctx, args, uow)
        self.crm.recheck(scoped, operation, table_namespace(scoped, args), uow)
        self._check_comment(ctx, args, uow)

    def apply_comment(self, ctx, plan, uow):
        messages = [plain(change.values) for change in plan.changes if change.resource.resource_type == "thread_messages"]
        ctx, table, item = self._opened(ctx, plan.arguments, uow)
        if messages:
            reject_owner_team_write(ctx, uow, "tables_comment")
        apply_records(ctx, plan, uow)
        for message in messages:
            auto_follow(uow, item, [message["recorder_id"]], "commenter")
            if message["author_id"] != message["recorder_id"]:
                auto_follow(uow, item, [message["author_id"]], "represented")
        # The only event of a comment. A change of the Table's data gets its own from the captured write.
        event = emit_event(uow, project_id=ctx.project_id, source_type="data_tables", source_id=table["id"], source_revision=table["revision"],
                           actor_id=ctx.principal_id, event_type="note_added", summary=table["title"], optional=followers(uow, item))
        if event is not None:
            attach_event(uow, item, [message["id"] for message in messages], event)
        row = uow.connection.execute("SELECT * FROM thread_messages WHERE project_id IS ? AND id=?",
                                     (ctx.project_id, messages[0]["id"])).fetchone()
        return {"table": self.crm.tables.view(ctx, table, uow), "thread_id": item.thread_id,
                "message": message_view(row, uow, self.crm.tasks.message_refs(ctx, uow))}

    def prepare_follow(self, ctx, args, options, uow):
        ctx, table, item = self._opened(ctx, args, uow)
        require(can_follow(uow, item, ctx.principal_id), "Only an active participant of this namespace can follow its items", "forbidden")
        builder = self._builder(ctx, "tables_follow", args, "Follow table" if args["following"] else "Unfollow table", table)
        plan_follow(builder, uow, item, args["following"])
        builder.effects.append("Changes only your own optional subscription to this table's discussion.")
        return builder.build()

    def apply_follow(self, ctx, plan, uow):
        ctx, table, item = self._opened(ctx, plan.arguments, uow)
        apply_records(ctx, plan, uow)
        if not plan.arguments["following"]:
            drop_legacy_subscription(uow, item, ctx.principal_id)
        return {"table_id": table["id"], **follow_state(uow, item, ctx.principal_id)}

    def record_membership(self, ctx, uow, before, after):
        """Tells of the change of an entry; ``before`` is None for a new one."""
        cells, old = after["cells_json"], before or {"cells_json": {}, "stage_id": None}
        if before is None:
            operation = "added"
        elif before["removed"] != after["removed"]:
            operation = "removed" if after["removed"] else "restored"
        else:
            operation = "updated"
        change = {"kind": MEMBERSHIP, "entry_id": after["id"], "record": record_ref(after["record_project_id"], after["record_task_id"]),
                  "operation": operation, "changed_fields": sorted(
                      key for key in cells.keys() | old["cells_json"].keys()
                      if before is None or old["cells_json"].get(key) != cells.get(key))}
        if after["stage_id"] != old["stage_id"]:
            change["stage"] = {"from": old["stage_id"], "to": after["stage_id"]}
        return system_entry(uow, ThreadItem(ctx.project_id, "table", after["table_id"]), recorder_id=ctx.principal_id,
                            body=f"An entry was {operation}.", change=change, at=timestamp(self.crm.clock))
