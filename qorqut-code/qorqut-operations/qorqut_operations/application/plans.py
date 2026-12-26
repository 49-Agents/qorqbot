from __future__ import annotations

import base64
from dataclasses import replace
from datetime import datetime, timezone
import json

from qorqut_operations.contracts import (ChangePreview, ChangeSet, DomainError, ExpectedTarget, FieldChange, PreparedChange,
                                         PreviewResource, ResourceRef, StructuredPreview, canonical_bytes, canonical_hash, plain,
                                         utc_text)
from qorqut_operations.storage.database import BEFORE_WRITING, active_tables
from qorqut_operations.storage.repositories import UNSET, decode_row

TEXT = {"type": "string", "minLength": 1, "maxLength": 2000}
IDENTITY = {**TEXT, "maxLength": 200}
# The public name of a record. Arguments take it wherever they take an id; the engine puts the id in its place first.
PUBLIC_ID = {"type": "string", "pattern": r"^[2-9a-hj-km-np-zA-HJ-KM-NP-Z]{6}$"}
UUID = {"type": "string", "anyOf": [{"format": "uuid"}, PUBLIC_ID]}
DATE = {"type": "string", "format": "date"}
PAGE = {"limit": {"type": "integer", "minimum": 1, "maximum": 200}, "cursor": {"type": "string", "maxLength": 2000}}
STAMPS = frozenset({"created_at", "updated_at"})
# Columns whose fields are compared and written one by one, as columns are.
FIELD_COLUMNS = frozenset({"fields_json", "cells_json", "$task"})
# What a clause of a Signoff can wait for.
AWAITED = {"tasks": "task", "task_outcomes": "outcome"}


def schema(properties=None, required=()):
    return {"type": "object", "properties": properties or {}, "required": list(required), "additionalProperties": False}


def utc_clock():
    return datetime.now(timezone.utc)


def timestamp(clock=utc_clock):
    now = clock()
    if now.tzinfo is None:
        raise ValueError("Domain clocks must return aware timestamps")
    return utc_text(now)


def require_revision(row, expected, *, argument="expected_revision"):
    """``argument`` is the caller's name for ``expected``."""
    current = row and row["revision"]
    if row is None:
        message = "Resource no longer exists"
    elif expected is None:
        message = f"{argument} is required: pass the record's current revision ({current})"
    else:
        message = f"The record changed: its revision is now {current}, not {expected}"
    if current != expected:
        raise DomainError("revision_conflict", message, current_revision=current)


def _select(uow, table, project_id, filters, limit, order=""):
    scope = uow.database.assembly.tables[table].scope_column
    if not scope:
        raise ValueError("Domain collection reads must be project scoped")
    clause, values = (f'"{scope}" IS NULL', []) if project_id is None else (f'"{scope}" = ?', [project_id])
    for condition, parameters in filters:
        if condition:
            clause += f" AND ({condition})"
            values += parameters
    return uow.connection.execute(f'SELECT * FROM "{table}" WHERE {clause}{order} LIMIT ?', [*values, limit]).fetchall()


def rows(uow, table, project_id, *, where="", parameters=(), maximum=20000):
    found = _select(uow, table, project_id, [(where, parameters)], maximum + 1)
    if len(found) > maximum:
        raise DomainError("result_too_large", "Narrow the query period or filters")
    return [decode_row(row) for row in found]


def bad_cursor():
    return DomainError("validation_error", "Invalid or differently scoped list cursor")


def page_position(arguments, project_id, operation):
    """The binding of a list's cursors to its scope and filters, and the sort key that the given cursor stands after."""
    filters = {name: value for name, value in arguments.items() if name not in PAGE}
    binding = canonical_hash({"project_id": project_id, "operation": operation, "filters": filters})
    if not arguments.get("cursor"):
        return binding, None
    try:
        position = json.loads(base64.urlsafe_b64decode(arguments["cursor"].encode("ascii")))
        valid = position["binding"] == binding and isinstance(position["after"], list)
    except (ValueError, TypeError, KeyError) as exc:
        raise bad_cursor() from exc
    if not valid:
        raise bad_cursor()
    return binding, tuple(position["after"])


def cursor_after(binding, position):
    return base64.urlsafe_b64encode(canonical_bytes({"binding": binding, "after": position})).decode()


def _cut(items, arguments, binding, key):
    limit = arguments.get("limit", 50)
    selected = items[:limit]
    return selected, cursor_after(binding, key(selected[-1])) if len(items) > limit else None


def page(items, arguments, project_id, operation, *, key=lambda row: (row.get("created_at", ""), row["id"]), reverse=True):
    binding, after = page_position(arguments, project_id, operation)
    items = sorted(items, key=key, reverse=reverse)
    if after is not None:
        try:
            items = [item for item in items if (key(item) < after if reverse else key(item) > after)]
        except TypeError as exc:
            raise bad_cursor() from exc
    return _cut(items, arguments, binding, key)


def newest_page(uow, table, project_id, arguments, operation, *, where="", parameters=()):
    """``page`` with its default key, for a list that SQL alone can filter: it reads only the rows of the page and one more."""
    binding, after = page_position(arguments, project_id, operation)
    if after is not None and [type(value) for value in after] != [str, str]:
        raise bad_cursor()
    found = _select(uow, table, project_id, [(where, parameters), (after and "(created_at, id) < (?, ?)", after)],
                    arguments.get("limit", 50) + 1, " ORDER BY created_at DESC, id DESC")
    return _cut([decode_row(row) for row in found], arguments, binding, lambda row: (row["created_at"], row["id"]))


def own_keys(table, tables=None):
    spec = active_tables(tables)[table]
    return [name for name in spec.keys if name != spec.scope_column]


def revision_column(table, tables):
    return tables[table].revision_column if table in tables else "revision"


def ref(table, key, project_id, namespace=None, *, tables=None):
    composite = len(own_keys(table, tables)) != 1 or isinstance(key, dict)
    return ResourceRef(table, canonical_bytes(key).decode() if composite else str(key), project_id, namespace)


class PlanBuilder:
    """Made inside ``prepare`` unless it is given ``tables``. ``version`` is the descriptor's."""

    def __init__(self, ctx, operation, arguments, title, *, clock=utc_clock, namespace=None, affected_scope=None,
                 tables=None, version=1):
        self.ctx, self.operation, self.arguments, self.title, self.version = ctx, operation, arguments, title, version
        self.tables, self.at = active_tables(tables), timestamp(clock)
        project = ctx.project_id
        self.namespace = namespace or (f"project:{project}" if project else "global")
        self.affected_scope = affected_scope or ({"kind": "project", "project_id": project} if project else {"kind": "global"})
        self.targets, self.changes, self.previews, self.resources, self.effects, self.facts = {}, [], [], [], [], []

    def expect(self, resource, before):
        spec = self.tables.get(resource.resource_type)
        column = spec and spec.revision_column
        pin = ExpectedTarget(resource, before.get(column) if before and column else None, exists=before is not None)
        earlier = self.targets.get(resource, pin)
        # The pin of a revision may follow one of mere existence.
        if earlier != pin and not (pin.exists and earlier == ExpectedTarget(resource)):
            raise DomainError("invalid_plan", "Prepared snapshots disagree")
        self.targets[resource] = pin
        return resource

    def record(self, table, key, before, values, *, action=None, operation_name=None, project_id=UNSET, label=None, namespace=None):
        if project_id is UNSET:
            project_id = self.ctx.project_id
        resource = self.expect(ref(table, key, project_id, namespace, tables=self.tables), before)
        action, values = action or ("update" if before else "insert"), plain(values)
        if action == "insert" and "created_at" in values:
            values["created_at"] = values["created_at"] or self.at
        self.changes.append(PreparedChange("record", resource, action, values, operation_name=operation_name))
        shown, old = PreviewResource(table, resource.resource_id, label or str(key)), before or {}
        after = dict.fromkeys(before) if action == "delete" else values
        self.resources.append(shown)
        self.previews.append(StructuredPreview(shown, tuple(
            FieldChange(name, old.get(name), value) for name, value in after.items()
            if name not in STAMPS and old.get(name) != value)))
        return resource

    def policy_effect(self, resource, operation, description):
        self.changes.append(PreparedChange("record", resource, "policy_effect", {"description": description}, operation_name=operation))

    def fact(self, label, text, at=None, *, answer=False):
        """A line below the change on the owner's card, which nothing carries out; ``at`` is the instant it tells of. With
        ``answer`` the one who proposes is told it too, as a warning of the answer that says the proposal waits."""
        self.facts.append({"label": label, "text": text, **({"at": at} if at else {}), **({"answer": True} if answer else {})})

    def build(self):
        resources = {}
        for resource in self.resources:
            named = plain(resource)
            resources.setdefault((named["resource_type"], named["resource_id"]), resource)
        preview = ChangePreview(self.title, self.arguments.get("rationale", ""), self.affected_scope, tuple(resources.values()),
                                tuple(self.previews), tuple(self.effects), tuple(self.facts))
        return ChangeSet(self.operation, self.version, self.ctx.principal_id, self.namespace, self.arguments, self.affected_scope,
                         tuple(self.targets.values()), tuple(self.changes), preview,
                         review_project_id=self.ctx.review_project_id, proposer_agent_id=self.ctx.agent_id)


def held_until(plan, when):
    """``plan``, which queues one job that sends something, with that job due at the UTC instant ``when``, or at once for None."""
    preview = {name: value for name, value in plain(plan.preview).items() if name not in ("not_before", "amend_and_approve")}
    if when is not None:
        preview |= {"not_before": when, "amend_and_approve": {"label": "Approve and send now", "changes": {"not_before": None}}}
    return replace(plan, preview=preview, changes=tuple(
        replace(change, values={**change.values, "next_retry_at": when}) if change.resource.resource_type == "jobs" else change
        for change in plan.changes))


def on_current_records(plan, moved, *, fixed=False):
    """``plan`` for records that changed since it was prepared; ``moved`` maps them to their rows of now.

    An update still applies when every field it writes holds what its preview shows as before; other fields keep their newer
    values. Anything else, and every such change of a ``fixed`` plan, is refused."""
    changes, tables, before = list(plan.changes), active_tables(), {}
    targets = {target.resource: target for target in plan.expected_targets}
    for item in plain(plan.preview).get("changes") or ():
        named = item["resource"]
        before.setdefault((named["resource_type"], named["resource_id"]), {}).update(
            (field["path"], field["before"]) for field in item.get("fields") or ())
    for resource, row in moved.items():
        column, overwritten = revision_column(resource.resource_type, tables), []
        shown = before.get((resource.resource_type, resource.resource_id), {})
        writes = [index for index, change in enumerate(changes)
                  if change.resource == resource and change.action != "policy_effect"]
        change = changes[writes[0]] if len(writes) == 1 else None
        if not fixed and change and (change.kind, change.action) == ("record", "update"):
            values = {name: value if name in STAMPS else _merged(name, shown.get(name, value), value, plain(row.get(name)), overwritten)
                      for name, value in plain(change.values).items()}
            if not overwritten:
                changes[writes[0]] = replace(change, values=values)
                targets[resource] = replace(targets[resource], revision=row[column])
                continue
        name = row.get("title") or row.get("name") or f"{resource.resource_type} {resource.resource_id}"
        raise DomainError("revision_conflict", ": ".join(filter(None, (
            f'"{name}" changed after this was prepared', ", ".join(sorted(overwritten))))), current_revision=row.get(column))
    return replace(plan, changes=tuple(changes), expected_targets=tuple(targets.values()))


def _merged(name, before, after, now, overwritten):
    """What a field that holds ``now`` holds after the write. Its name joins ``overwritten`` when that loses a newer value."""
    if name not in FIELD_COLUMNS or any(not isinstance(value, dict | None) for value in (before, after, now)):
        if now != before and now != after:
            overwritten.append(name.removesuffix("_json"))
        return after
    before, after, merged = before or {}, after or {}, dict(now or {})
    for field in before.keys() | after.keys():
        old, new = before.get(field), after.get(field)
        if old != new:
            value = _merged(field, old, new, merged.pop(field, None), overwritten)
            if field in after or field in FIELD_COLUMNS and value:
                merged[field] = value
    return merged


def _guards():
    from qorqut_operations.signoffs.dependencies import note_write
    from qorqut_operations.tasks.outcomes import check_task_write, guard_plan
    return note_write, check_task_write, guard_plan


BEFORE_WRITING.append(_guards)


def apply_records(ctx, plan, uow):
    """The rows it wrote, in order. File effects and policy markers are none."""
    note_write, check_task_write, guard_plan = _guards()
    guard_plan(ctx, plan, uow)
    hooks, written = uow.database.assembly.record_hooks, []
    revisions = {target.resource: target.revision for target in plan.expected_targets}
    for change in plan.changes:
        resource, action, table = change.resource, change.action, change.resource.resource_type
        if change.kind == "file" or action == "policy_effect":
            continue
        if change.kind not in ("record", "job"):
            raise DomainError("invalid_plan", "Unknown prepared effect kind")
        repository, values = uow.repository(table, project_id=resource.project_id), plain(change.values)
        key = resource.resource_id if len(own_keys(table)) == 1 else json.loads(resource.resource_id)
        if (table, action) == ("context_reviews", "append_context_review"):
            # Append-only and outside the shared history; the commit time is all that the plan does not fix.
            written.append(repository.insert({**values, "created_at": timestamp()}))
            continue
        check_task_write(uow, change)
        awaited = AWAITED.get(table) if action != "insert" else None
        previous = repository.get(key) if awaited else None
        applied = hooks.apply_effect(ctx, plan, change, uow, repository, key, values)
        if applied is None:
            before = after = None
            if action == "insert":
                after = repository.insert(values)
            elif action == "update":
                before = repository.get(key) if table in hooks.tracked_tables else None
                after = repository.update(key, values, expected_revision=revisions[resource],
                                          force_revision=bool(hooks.force_revision(plan, change)))
            elif action == "delete":
                before = repository.delete(key, expected_revision=revisions[resource])
            else:
                raise DomainError("invalid_plan", "Unrecognized prepared record action")
            hooks.record_applied(uow, plan, table, before, after)
            applied = [after or before]
        written.extend(applied)
        if previous is not None:
            note_write(uow, awaited, resource.resource_id, previous, repository.get(key))
    return written


def prepare_job(builder, uow, kind, arguments, *, programs, definition_extra=None):
    if not hasattr(programs, "prepare_job") or programs.get(kind) is None:
        raise DomainError("operation_unavailable", "Named background program is not installed")
    return programs.prepare_job(builder, uow, kind, arguments, definition_extra=definition_extra)
