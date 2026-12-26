"""Plans the changes of Actions. Each writes the row and one immutable revision with the accepted state; the operation that applies
such a plan must ``settle`` it in the same transaction."""

from __future__ import annotations

from qorqut_operations.application.plans import UNSET
from qorqut_operations.contracts import new_id
from qorqut_operations.discussion.events import emit_event
from qorqut_operations.discussion.follows import ThreadItem, auto_follow, followers
from qorqut_operations.tags.catalog import distinct_labels, item_labels, plan_item_tags, tag_snapshots
from . import models
from .scope import find, links

EVENT_TYPES = {"add": "created", "edit": "updated", "remove": "withdrawn"}


def occurrence_columns(occurrence) -> dict:
    """``occurrence`` is what ``local_time`` returns."""
    return {"occurred_at": occurrence["occurred_at"], "occurred_date": occurrence["real_date"], "occurred_hour": occurrence["real_hour"],
            "time_precision": occurrence["time_precision"], "time_zone": occurrence["time_zone"]}


def _link(builder, uow, row, project_id, *, remove=False, operation_name=None):
    key = {"action_id": row["id"], "project_id": project_id}
    before, values, action = None, {**key, "created_at": builder.at}, "insert"
    if remove:
        before, values, action = uow.repository("action_projects").get(key), {}, "delete"
    # The link of an Action to the project that stores it is a record of that project; any other is one of Global.
    builder.record("action_projects", key, before, values, action=action, operation_name=operation_name, label=project_id,
                   project_id=project_id if row["project_id"] == project_id else None)


def _revise(builder, row, operation, projects, tags, provenance):
    """Plans the revision that keeps ``row`` as the change leaves it. ``tags`` are catalog snapshots."""
    key = {"action_id": row["id"], "revision": row["revision"]}
    state = {"text": row["action_text"], "category": row["category"], "origin": row["origin"], "tag_snapshots": tags,
             "related_objects": row["related_objects_json"], "project_ids": sorted(projects), "refs": row["refs_json"],
             "occurred": {"at": row["occurred_at"], "date": row["occurred_date"], "hour": row["occurred_hour"],
                          "precision": row["time_precision"], "time_zone": row["time_zone"]},
             "withdrawn": operation == "remove"}
    builder.record("action_revisions", key, None, {
        "project_id": row["project_id"], **key, "operation": operation, "snapshot_json": state, "recorded_by": builder.ctx.principal_id,
        "performed_by": row["performed_by"], "provenance_json": provenance or {}, "created_at": builder.at},
        project_id=row["project_id"], label=f"{row['id']}:{row['revision']}")


def new_action(builder, uow, *, text, category, projects, occurrence, origin, refs=None, tags=(), related=(), performer=UNSET,
               identity=None, operation_name=None, provenance=None) -> dict:
    """Returns the planned row. ``performer`` is the caller unless it is given, and None when nobody is known."""
    recorder = builder.ctx.principal_id
    text = models.validate_text(text, origin)
    values = {"id": identity or new_id(), "category": category, "action_text": text, "origin": origin,
              "performed_by": recorder if performer is UNSET else performer, "recorded_by": recorder,
              **occurrence_columns(occurrence), "refs_json": models.named_references(refs or {}),
              "related_objects_json": models.related_objects(related), "withdrawn": 0, "created_at": builder.at, "updated_at": builder.at}
    builder.record("action_logs", values["id"], None, values, operation_name=operation_name, label=models.one_line(text))
    row = {**values, "project_id": builder.ctx.project_id, "revision": 1}
    for project_id in projects:
        _link(builder, uow, row, project_id, operation_name=operation_name)
    planned = plan_item_tags(builder, uow, "action", row["id"], row["project_id"], distinct_labels(tags), created=True)
    _revise(builder, row, "add", projects, planned["tags"], provenance)
    return {**values, "revision": 1}


def change_action(builder, uow, before: dict, *, operation, changes: dict, projects=None, tags=None, provenance=None) -> None:
    """``operation`` is ``edit`` or ``remove``. ``projects`` and ``tags`` left at None stay as they are."""
    item = before["project_id"], "action", before["id"]
    linked, labels = links(uow, before["id"]), item_labels(uow, *item)
    projects = linked if projects is None else projects
    wanted = labels if tags is None else distinct_labels(tags)
    if (operation == "edit" and changes.items() <= before.items() and {*projects} == {*linked}
            and {*map(str.casefold, wanted)} == {*map(str.casefold, labels)}):
        raise models.invalid("The correction changes nothing; supply a different value")
    row = {**before, **changes, "revision": before["revision"] + 1}
    builder.record("action_logs", before["id"], before, {**changes, "updated_at": builder.at}, project_id=before["project_id"],
                   label=models.one_line(row["action_text"]))
    if tags is None:
        kept = tag_snapshots(uow, *item)
    else:
        kept = plan_item_tags(builder, uow, "action", before["id"], before["project_id"], wanted)["tags"]
    for project_id in sorted({*linked} - {*projects}):
        _link(builder, uow, row, project_id, remove=True)
    for project_id in projects:
        if project_id not in linked:
            _link(builder, uow, row, project_id)
    _revise(builder, row, operation, projects, kept, provenance)


def announce(ctx, uow, row, event_type):
    """Tells the followers of the Action; returns the event id, or None when there is nobody to tell."""
    return emit_event(uow, project_id=row["project_id"], source_type="actions", source_id=row["id"], source_revision=row["revision"],
                      actor_id=ctx.principal_id, event_type=event_type, summary=models.one_line(row["action_text"]),
                      optional=followers(uow, ThreadItem(row["project_id"], "action", row["id"])))


def settle(ctx, plan, uow, *, on_revision) -> list[dict]:
    """After ``apply_records``, in the same transaction: hands each new revision to ``on_revision(ctx, stored_revision, uow)``, which
    returns the id of the input it queued or None, and tells the followers."""
    settled = []
    for change in plan.changes:
        if (change.resource.resource_type, change.action) != ("action_revisions", "insert"):
            continue
        key = {name: change.values[name] for name in ("action_id", "revision")}
        revision = uow.repository("action_revisions", project_id=change.values["project_id"]).get(key, required=True)
        input_id, row = on_revision(ctx, revision, uow), find(uow, key["action_id"])
        if revision["operation"] == "add":
            auto_follow(uow, ThreadItem(row["project_id"], "action", row["id"]), [row["recorded_by"]], "creator")
        settled.append({**key, "input_id": input_id, "event_id": announce(ctx, uow, row, EVENT_TYPES[revision["operation"]])})
    return settled
