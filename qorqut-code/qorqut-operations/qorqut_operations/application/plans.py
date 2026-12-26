"""Small shared helpers for explicit domain plans, not a caller-controlled CRUD API.

``PlanBuilder`` prepares an exact ``ChangeSet`` from a domain's snapshot reads, and ``apply_records`` writes its
record effects inside the applying transaction. Table specifications come from the running unit's frozen assembly
(or an explicit ``tables`` mapping); the domain-specific behaviour v1 interleaved here (Story event allocation,
collection limits, legacy Action inserts, forced aggregate revisions, shared history) is reached only through the
assembly's ``RecordEffectHooks``."""

from __future__ import annotations

import base64
from dataclasses import replace
from datetime import datetime, timezone
import json
import re

from qorqut_operations.contracts import (ChangePreview, ChangeSet, DomainError, ExpectedTarget, FieldChange,
    PreparedChange, PreviewResource, ResourceRef, StructuredPreview, canonical_bytes, canonical_hash, plain, selected_namespace)
from qorqut_operations.storage.database import active_tables
from qorqut_operations.storage.repositories import decode_row

TEXT = {"type": "string", "minLength": 1, "maxLength": 2000}
IDENTITY = {"type": "string", "minLength": 1, "maxLength": 200}
# A public id: six characters of the one pool's alphabet (no 0/o, 1/l/i), in either case. Every field that names a record
# by an id accepts the record's public name too; the engine translates it to the internal id before validation
# (``records.public_inputs``).
PUBLIC_ID = {"type": "string", "pattern": r"^[2-9a-hj-km-np-zA-HJ-KM-NP-Z]{6}$"}
UUID = {"type": "string", "anyOf": [{"format": "uuid"}, PUBLIC_ID]}
DATE = {"type": "string", "format": "date"}
REVISION = {"type": "integer", "minimum": 1}
PAGE = {"limit": {"type": "integer", "minimum": 1, "maximum": 200}, "cursor": {"type": "string", "maxLength": 2000}}
NAME = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
UNSET = object()


def schema(properties=None, required=()):
    return {"type": "object", "properties": properties or {}, "required": list(required), "additionalProperties": False}


def utc_clock():
    return datetime.now(timezone.utc)


def timestamp(clock=utc_clock):
    value = clock()
    if value.tzinfo is None:
        raise ValueError("Domain clocks must return aware timestamps")
    return value.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def require_revision(row, expected, *, argument="expected_revision"):
    """Hold a write to the revision its caller read. ``argument`` names the caller's field in the refusal.

    The code is ``revision_conflict`` in every case (clients branch on it); the message tells an omitted revision
    apart from a stale one, and both carry ``current_revision`` so the caller can retry without another read."""
    if row is None:
        if expected is not None:
            raise DomainError("revision_conflict", "Resource no longer exists")
    elif expected is None:
        raise DomainError("revision_conflict", f"{argument} is required: pass the record's current revision "
                          f"({row['revision']})", current_revision=row["revision"])
    elif row["revision"] != expected:
        raise DomainError("revision_conflict", f"The record changed: its revision is now {row['revision']}, not {expected}",
                          current_revision=row["revision"])


def rows(uow, table, project_id, *, where="", parameters=(), maximum=20000):
    spec = uow.database.assembly.tables[table]
    if not spec.scope_column:
        raise ValueError("Domain collection reads must be project scoped")
    clause = f'"{spec.scope_column}" = ?' if project_id is not None else f'"{spec.scope_column}" IS NULL'
    values = [project_id] if project_id is not None else []
    if where:
        clause += " AND (" + where + ")"
        values += list(parameters)
    found = uow.connection.execute(f'SELECT * FROM "{table}" WHERE {clause} LIMIT ?', [*values, maximum + 1]).fetchall()
    if len(found) > maximum:
        raise DomainError("result_too_large", "Narrow the query period or filters")
    return [decode_row(row) for row in found]


def page_position(arguments, project_id, operation):
    binding = canonical_hash({"project_id": project_id, "operation": operation,
                              "filters": {k: v for k, v in arguments.items() if k not in ("cursor", "limit")}})
    cursor = arguments.get("cursor")
    after = None
    if cursor:
        try:
            decoded = json.loads(base64.urlsafe_b64decode(cursor.encode("ascii")))
            if decoded["binding"] != binding or not isinstance(decoded["after"], list):
                raise ValueError
            after = tuple(decoded["after"])
        except (ValueError, TypeError, KeyError, UnicodeError) as exc:
            raise DomainError("validation_error", "Invalid or differently scoped list cursor") from exc
    return binding, after


def page(items, arguments, project_id, operation, *, key=lambda row: (row.get("created_at", ""), row["id"]), reverse=True):
    binding, after = page_position(arguments, project_id, operation)
    items = sorted(items, key=key, reverse=reverse)
    if after is not None:
        try:
            items = [item for item in items if (key(item) < after if reverse else key(item) > after)]
        except TypeError as exc:
            raise DomainError("validation_error", "Invalid or differently scoped list cursor") from exc
    limit = arguments.get("limit", 50)
    selected = items[:limit]
    next_cursor = None
    if len(items) > limit:
        next_cursor = page_cursor(binding, key(selected[-1]))
    return selected, next_cursor


def page_cursor(binding, after):
    return base64.urlsafe_b64encode(canonical_bytes({"binding": binding, "after": after})).decode("ascii")


def newest_page(uow, table, project_id, arguments, operation, *, where="", parameters=()):
    """One page of ``table`` newest first by ``(created_at, id)``, read and limited in SQL.

    The same order and cursors as ``page`` with its default key, for a list whose filters are all SQL: only the page's
    rows (and one more, to know whether another page follows) are read."""
    binding, after = page_position(arguments, project_id, operation)
    clauses, values = ([where], list(parameters)) if where else ([], [])
    if after is not None:
        if len(after) != 2 or not all(isinstance(value, str) for value in after):
            raise DomainError("validation_error", "Invalid or differently scoped list cursor")
        clauses.append("(created_at, id) < (?, ?)")
        values += list(after)
    spec = uow.database.assembly.tables[table]
    if not spec.scope_column:
        raise ValueError("Domain collection reads must be project scoped")
    clause = f'"{spec.scope_column}" = ?' if project_id is not None else f'"{spec.scope_column}" IS NULL'
    scope = [project_id] if project_id is not None else []
    limit = arguments.get("limit", 50)
    condition = clause + "".join(" AND (" + part + ")" for part in clauses)
    found = [decode_row(row) for row in uow.connection.execute(
        f'SELECT * FROM "{table}" WHERE {condition} ORDER BY created_at DESC, id DESC LIMIT ?', [*scope, *values, limit + 1])]
    selected = found[:limit]
    return selected, (page_cursor(binding, [selected[-1]["created_at"], selected[-1]["id"]]) if len(found) > limit else None)


def ref(table, key, project_id, namespace=None, *, tables=None):
    spec = active_tables(tables)[table]
    keys = tuple(value for value in spec.keys if value != spec.scope_column)
    identity = str(key) if len(keys) == 1 and not isinstance(key, dict) else canonical_bytes(key).decode()
    return ResourceRef(table, identity, project_id, namespace)


def record_key(resource, *, tables=None):
    spec = active_tables(tables)[resource.resource_type]
    keys = tuple(value for value in spec.keys if value != spec.scope_column)
    return resource.resource_id if len(keys) == 1 else json.loads(resource.resource_id)


class PlanBuilder:
    def __init__(self, ctx, operation, arguments, title, *, clock=utc_clock, namespace=None, affected_scope=None,
                 tables=None, version=1):
        self.ctx, self.operation, self.arguments, self.title = ctx, operation, arguments, title
        # The registered descriptor's version: an operation whose input or effect contract changed incompatibly declares a higher one.
        self.version = version
        # Without an explicit catalog a builder uses the running unit's, so it must be made inside prepare.
        self.tables = active_tables(tables)
        # A Global context (no selected project) defaults to the Global namespace.
        self.namespace = namespace or selected_namespace(ctx, arguments)
        self.affected_scope = affected_scope or ({"kind": "project", "project_id": ctx.project_id}
                                                 if ctx.project_id else {"kind": "global"})
        self.at = timestamp(clock)
        self.targets, self.changes, self.previews, self.resources, self.effects = {}, [], [], [], []
        self.facts = []

    def expect(self, resource, before):
        spec = self.tables.get(resource.resource_type)
        revision = before.get(spec.revision_column) if before and spec and spec.revision_column else None
        expected = ExpectedTarget(resource, revision=revision, exists=before is not None)
        old = self.targets.get(resource)
        if old is not None and old != expected:
            # A revision pin may tighten an earlier existence-only pin.
            if old != ExpectedTarget(resource, exists=True) or not expected.exists:
                raise DomainError("invalid_plan", "Prepared snapshots disagree")
        self.targets[resource] = expected
        return resource

    def record(self, table, key, before, values, *, action=None, operation_name=None, project_id=UNSET, label=None, namespace=None):
        project_id = self.ctx.project_id if project_id is UNSET else project_id
        resource = self.expect(ref(table, key, project_id, namespace, tables=self.tables), before)
        action = action or ("update" if before else "insert")
        values = plain(values)
        if action == "insert" and "created_at" in values:
            values["created_at"] = values["created_at"] or self.at
        self.changes.append(PreparedChange("record", resource, action, values, operation_name=operation_name))
        preview = PreviewResource(table, resource.resource_id, label or str(key))
        self.resources.append(preview)
        visible = values if action != "delete" else {key: None for key in before}
        fields = tuple(FieldChange(key, (before or {}).get(key), value) for key, value in visible.items()
                       if key not in {"created_at", "updated_at"} and (before or {}).get(key) != value)
        self.previews.append(StructuredPreview(preview, fields))
        return resource

    def policy_effect(self, resource, operation, description):
        self.changes.append(PreparedChange("record", resource, "policy_effect", {"description": description}, operation_name=operation))

    def fact(self, label, text, at=None, *, answer=False):
        """One line the owner's card shows below the change: who it reaches, what came before, how many. The program reads it
        itself; it is no part of what is carried out. ``at`` is the instant of what it tells, shown in the owner's zone. With
        ``answer`` the one who proposes is told it too, as a warning of the answer that says the proposal waits."""
        self.facts.append({"label": label, "text": text, **({"at": at} if at else {}), **({"answer": True} if answer else {})})

    def build(self):
        scope = self.affected_scope
        resources = {}
        for resource in self.resources:
            value = plain(resource)
            resources.setdefault((value["resource_type"], value["resource_id"]), resource)
        return ChangeSet(self.operation, self.version, self.ctx.principal_id, self.namespace, self.arguments, scope,
            tuple(self.targets.values()), tuple(self.changes), ChangePreview(self.title, self.arguments.get("rationale", ""), scope,
                tuple(resources.values()), tuple(self.previews), tuple(self.effects), tuple(self.facts)),
            review_project_id=self.ctx.review_project_id, proposer_agent_id=self.ctx.agent_id)


def held_until(plan, when):
    """``plan``, which queues one job that sends something, with that job not due before ``when`` (a UTC instant), or due at
    once without it. The card shows the time and offers the owner to have it sent at once instead."""
    preview = {key: value for key, value in plain(plan.preview).items() if key not in {"not_before", "amend_and_approve"}}
    if when is not None:
        preview.update(not_before=when, amend_and_approve={"label": "Approve and send now", "changes": {"not_before": None}})
    return replace(plan, preview=preview, changes=tuple(
        replace(change, values={**plain(change.values), "next_retry_at": when}) if change.resource.resource_type == "jobs"
        else change for change in plan.changes))


# A column that holds independent fields: each is compared and written on its own, as a column is.
FIELD_COLUMNS = frozenset({"fields_json", "cells_json", "$task"})
STAMPS = frozenset({"created_at", "updated_at"})


def on_current_records(plan, moved, *, fixed=False):
    """``plan`` as it applies to records that changed after it was prepared.

    ``moved`` maps a resource to its current row. An update stays exactly what its preview shows as long as nobody changed
    a field it writes: those fields must still hold the value the preview shows as before, and every other field keeps its
    current value. Anything else, and every change of a ``fixed`` plan, is a ``revision_conflict`` that names the record and
    the fields."""
    changes, targets = list(plan.changes), {target.resource: target for target in plan.expected_targets}
    tables, shown = active_tables(), {}
    for item in plain(plan.preview).get("changes") or ():
        resource = item["resource"]
        shown.setdefault((resource["resource_type"], resource["resource_id"]), {}).update(
            {field["path"]: field for field in item.get("fields") or ()})
    for resource, row in moved.items():
        written = [index for index, change in enumerate(changes) if change.resource == resource and change.action != "policy_effect"]
        revision = tables[resource.resource_type].revision_column if resource.resource_type in tables else "revision"
        fields = shown.get((resource.resource_type, resource.resource_id), {})
        lost = []
        if not fixed and len(written) == 1 and changes[written[0]].kind == "record" and changes[written[0]].action == "update":
            change = changes[written[0]]
            values = {}
            for key, after in plain(change.values).items():
                before = fields[key]["before"] if key in fields else after
                values[key] = after if key in STAMPS else _written(key, before, after, plain(row.get(key)), lost)
            if not lost:
                changes[written[0]] = replace(change, values=values)
                targets[resource] = replace(targets[resource], revision=row[revision])
                continue
        name = row.get("title") or row.get("name") or f"{resource.resource_type} {resource.resource_id}"
        raise DomainError("revision_conflict", f"\"{name}\" changed after this was prepared"
                          + (": " + ", ".join(sorted(lost)) if lost else ""),
                          current_revision=row.get(revision))
    return replace(plan, changes=tuple(changes), expected_targets=tuple(targets.values()))


def _written(key, before, after, now, lost):
    """What one field holds after the write, given its value ``now``; a field written over a newer value joins ``lost``."""
    if key in FIELD_COLUMNS and all(value is None or isinstance(value, dict) for value in (before, after, now)):
        # A record without any of these fields has no value here at all: that is an empty set of fields.
        before, after, merged = before or {}, after or {}, dict(now or {})
        for name in before.keys() | after.keys():
            if before.get(name) == after.get(name):
                continue
            value = _written(name, before.get(name), after.get(name), merged.get(name), lost)
            if name in after or name in FIELD_COLUMNS and value:
                merged[name] = value
            else:
                merged.pop(name, None)
        return merged
    if now not in (before, after):
        lost.append(key.removesuffix("_json"))
    return after


def apply_records(ctx, plan, uow):
    """Apply a plan's record/job effects in order; file effects and policy markers are not rows.

    The engine's own ``append_context_review`` effect (a review decision, its commit time allocated here) is written
    directly. Every other effect is first offered to the domain's ``apply_effect`` hook (a returned sequence means the
    domain wrote it); otherwise it is the generic insert/update/delete with revision CAS against the prepared target."""
    from qorqut_operations.signoffs.dependencies import note_write
    from qorqut_operations.tasks.outcomes import check_task_write, guard_plan
    guard_plan(ctx, plan, uow)
    hooks = uow.database.assembly.record_hooks
    targets = {target.resource: target for target in plan.expected_targets}
    result = []
    for change in plan.changes:
        if change.kind == "file" or change.action == "policy_effect":
            continue
        if change.kind not in {"record", "job"}:
            raise DomainError("invalid_plan", "Unknown prepared effect kind")
        table = change.resource.resource_type
        repository = uow.repository(table, project_id=change.resource.project_id)
        key = record_key(change.resource)
        values = plain(change.values)
        if change.action == "append_context_review" and table == "context_reviews":
            # An engine-owned effect: the decision's content, identity, attribution and source token are frozen in the
            # prepared plan; only its commit time is allocated here, in the applying transaction. Review decisions are
            # append-only and, as in v1, record no shared-history event.
            values["created_at"] = timestamp()
            result.append(repository.insert(values))
            continue
        check_task_write(uow, change)
        # Clauses may wait on a Task or an outcome: read it around the write to see whether this write ends it.
        waited = {"tasks": "task", "task_outcomes": "outcome"}.get(table) if change.action != "insert" else None
        previous = repository.get(key) if waited else None
        applied = hooks.apply_effect(ctx, plan, change, uow, repository, key, values)
        if applied is not None:
            result.extend(applied)
        elif change.action == "insert":
            result.append(repository.insert(values))
            hooks.record_applied(uow, plan, table, None, result[-1])
        elif change.action == "update":
            before = repository.get(key) if table in hooks.tracked_tables else None
            result.append(repository.update(key, values, expected_revision=targets[change.resource].revision,
                                            force_revision=bool(hooks.force_revision(plan, change))))
            hooks.record_applied(uow, plan, table, before, result[-1])
        elif change.action == "delete":
            result.append(repository.delete(key, expected_revision=targets[change.resource].revision))
            hooks.record_applied(uow, plan, table, result[-1], None)
        else:
            raise DomainError("invalid_plan", "Unrecognized prepared record action")
        if previous is not None:
            note_write(uow, waited, change.resource.resource_id, previous, repository.get(key))
    return result


def prepare_job(builder, uow, kind, arguments, *, programs, definition_extra=None):
    """Prepare a background job through the host's registered programs (a typed port, not imported here)."""
    if not hasattr(programs, "prepare_job") or programs.get(kind) is None:
        raise DomainError("operation_unavailable", "Named background program is not installed")
    return programs.prepare_job(builder, uow, kind, arguments, definition_extra=definition_extra)
