"""What happened to a Task: its own discussion, the emails, messages and developments that agents recorded, and the changes of its entries
in CRM Tables whose discussion the reader may read.

A recorded observation is only data. It sends, fetches and approves nothing, and a correction is a new one that names the first."""

from __future__ import annotations

import base64
from collections.abc import Mapping
from datetime import datetime, timedelta
from functools import partial
from itertools import islice
import json
import re
from urllib.parse import urlsplit

from qorqut_operations.application.plans import PlanBuilder, apply_records, require_revision, schema, timestamp
from qorqut_operations.contracts import DomainError, canonical_bytes, canonical_hash, new_id, utc_text
from qorqut_operations.errors import require
from qorqut_operations.records.locate import namespace
from qorqut_operations.tasks.relocation import journey_spans
from qorqut_operations.tasks.scope import task_context, task_namespace
from qorqut_operations.team_channel import reject_owner_team_write
from .access import Reader, record_ref, task_resource

RECORD = "crm_activity_record"
EVENT_KINDS = ("email", "message", "development")
# The bounds of the parts of a source.
SOURCE_LIMITS = {**dict.fromkeys(("provider", "account_key", "thread_id", "message_id"), 500), "url": 4000, "title": 500}
SOURCE = schema({"kind": {"enum": ["email", "message", "external", "manual"]},
                 **{name: {"type": "string", "minLength": 1, "maxLength": limit} for name, limit in SOURCE_LIMITS.items()}}, ("kind",))
KEY_LIMIT = 300
CLOCK_SKEW = timedelta(minutes=5)
PAGE_MAXIMUM = 100
BATCH = 100
MISSING = "Task does not exist in this scope"


def _clean(value, label, limit):
    require(isinstance(value, str) and 0 < len(value) <= limit and not re.search(r"[\0-\x1f\x7f]", value),
            f"{label} must be text of at most {limit} characters without control characters")
    return value


def _checked_url(value):
    """A link that is safe to show. Nothing ever opens it here."""
    _clean(value, "A source URL", SOURCE_LIMITS["url"])
    require(not re.search(r"[\s\\]", value), "A source URL cannot contain whitespace")
    try:
        parts = urlsplit(value)
        parts.port  # raises for an invalid one
    except ValueError as exc:
        raise DomainError("validation_error", "A source URL must be a valid http or https link") from exc
    require(parts.scheme in ("http", "https") and parts.hostname, "A source URL must be an http or https link with a host")
    require("@" not in parts.netloc, "A source URL cannot contain embedded credentials")
    return value


def _checked_source(source):
    require(isinstance(source, Mapping) and source.get("kind") in SOURCE["properties"]["kind"]["enum"], "A recorded source names its kind")
    given = {name: source[name] for name in ("provider", "account_key", "thread_id", "message_id", "title", "url")
             if source.get(name) is not None}
    return {"kind": source["kind"], **{name: _checked_url(value) if name == "url" else _clean(value, f"Source {name}", SOURCE_LIMITS[name])
                                       for name, value in given.items()}}


def _observed_at(value, now):
    try:
        at = datetime.fromisoformat(value)
        if at.utcoffset() is None:
            raise ValueError
        text = utc_text(at)
    except (ValueError, OverflowError) as exc:
        raise DomainError("validation_error", "occurred_at must be a timestamp with a timezone") from exc
    require(at <= datetime.fromisoformat(now) + CLOCK_SKEW, "occurred_at cannot be in the future")
    return text


def _key(kind):
    """The id of an activity, unique over all kinds and scopes, as SQL over its row."""
    return f"({kind} || ':' || CASE WHEN project_id IS NULL THEN 'global' ELSE 'project:' || project_id END || ':' || id)"


def _newest(uow, source, values, when, key, after, limit):
    """The newest rows of ``source`` before the position ``after``, each with its own as ``_at`` and ``_key``."""
    if after:
        source, values = f"{source} AND ({when},{key})<(?,?)", [*values, *after]
    return [dict(row) for row in uow.connection.execute(
        f"SELECT *, {when} AS _at, {key} AS _key FROM {source} ORDER BY {when} DESC, {key} DESC LIMIT ?", [*values, limit])]


class Activity:
    def __init__(self, crm):
        self.crm = crm

    # Recording. The text joins the history of the Task as a comment does, so the same rights and rules hold.

    @staticmethod
    def _task(ctx, args, uow):
        ctx = task_context(ctx, args, uow)
        reject_owner_team_write(ctx, uow, "tasks_comment")
        row = uow.repository("tasks", project_id=ctx.project_id).get(args["task_id"])
        require(row, MISSING, "not_found")
        return ctx, row

    @staticmethod
    def _recorded(ctx, args, uow):
        """The observation that has the key already, or None. An import that runs again finds what it wrote."""
        return uow.connection.execute("SELECT * FROM crm_activity_events WHERE project_id IS ? AND task_id=? AND event_key=?",
                                      (ctx.project_id, args["task_id"], args["event_key"])).fetchone()

    def prepare_record(self, ctx, args, options, uow):
        ctx, task = self._task(ctx, args, uow)
        if options.expected_revision is not None:
            require_revision(task, options.expected_revision)
        builder = PlanBuilder(ctx, RECORD, args, "Record observation", clock=self.crm.clock)
        builder.expect(task_resource(ctx.project_id, task["id"]), task)
        source, occurred = _checked_source(args["source"]), _observed_at(args["occurred_at"], builder.at)
        key, corrects = _clean(args["event_key"], "An event key", KEY_LIMIT), args.get("corrects_event_id")
        if corrects is not None:
            earlier = uow.repository("crm_activity_events", project_id=ctx.project_id).get(corrects)
            require(earlier and earlier["task_id"] == task["id"], "A correction must name an earlier observation of the same Task")
        content = {"kind": args["kind"], "summary": args["summary"], "body": args["body"], "occurred_at": occurred,
                   "source": source, "corrects_event_id": corrects}
        digest = canonical_hash(content)
        if existing := self._recorded(ctx, args, uow):
            require(existing["content_hash"] == digest, "This event key already recorded different content for the Task", "conflict",
                    details={"event_id": existing["id"]})
            builder.effects.append("The observation was already recorded; nothing is written.")
            return builder.build()
        identity = new_id()
        builder.record("crm_activity_events", identity, None, {
            "id": identity, "task_id": task["id"], "event_key": key, "kind": args["kind"], "summary": args["summary"].strip(),
            "body": args["body"], "occurred_at": occurred, "recorded_at": builder.at, "recorded_by": ctx.principal_id,
            "source_json": source, "corrects_event_id": corrects, "content_hash": digest}, label=key)
        builder.effects.append("Records what an agent observed in an email, message or development. It sends nothing, fetches nothing and "
                               "approves nothing, and it changes no Task field.")
        return builder.build()

    def validate_record(self, ctx, plan, uow):
        args = plan.arguments
        ctx, _ = self._task(ctx, args, uow)
        for change in plan.changes:
            values, named = change.values, (args["task_id"], args["event_key"], ctx.principal_id)
            require((change.resource.resource_type, change.action) == ("crm_activity_events", "insert")
                    and (values["task_id"], values["event_key"], values["recorded_by"]) == named,
                    "The change must record the observation the request names", "invalid_plan")
            _checked_source(values["source_json"])

    def validate_replay(self, ctx, args, saved, uow):
        if saved.status == "ok":
            scoped, _ = self._task(ctx, args, uow)
            self.crm.recheck(scoped, RECORD, task_namespace(ctx, args), uow)

    def apply_record(self, ctx, plan, uow):
        ctx = task_context(ctx, plan.arguments, uow)
        if plan.changes:
            reject_owner_team_write(ctx, uow, "tasks_comment")
        written = apply_records(ctx, plan, uow)
        return {"event": self._recorded_view(self._recorded(ctx, plan.arguments, uow), uow), "duplicate": not written}

    # The views of the three kinds of activity

    @staticmethod
    def _actor(principal_id, uow):
        found = uow.repository("principals").get(principal_id) if principal_id else None
        return found and {"id": found["id"], "kind": found["kind"], "display_name": found.get("display_name", "")}

    def _recorded_view(self, row, uow):
        source, project_id, corrects = json.loads(row["source_json"]), row["project_id"], row["corrects_event_id"]
        about = {"label": source.get("title"), "url": source.get("url")}
        view = {**{name: row[name] for name in ("kind", "occurred_at", "recorded_at", "summary", "body")}, "origin": "recorded",
                "id": f"{row['kind']}:{namespace(project_id)}:{row['id']}", "actor": self._actor(row["recorded_by"], uow),
                "source": {"type": "crm_activity_event", "id": row["id"], "project_id": project_id,
                           **{name: value for name, value in about.items() if value}, "reference": source}}
        if corrects:
            kind = uow.connection.execute("SELECT kind FROM crm_activity_events WHERE project_id IS ? AND id=?",
                                          (project_id, corrects)).fetchone()[0]
            view["change"] = {"kind": "correction", "corrects_event_id": corrects, "corrects": f"{kind}:{namespace(project_id)}:{corrects}"}
        return view

    def _own_view(self, task, row, uow):
        speaker, recorder = row["author_id"] or row["recorder_id"], row["recorder_id"]
        actor = self._actor(speaker, uow)
        if recorder != speaker:
            actor = {**(actor or {}), "recorder_id": recorder, "attribution": json.loads(row["attribution_json"])}
        return {"id": row["_key"], "kind": row["kind"], "occurred_at": row["created_at"], "recorded_at": row["created_at"], "actor": actor,
                "summary": row["summary"] or " ".join(row["body"].split())[:500] or "(empty)", "body": row["body"], "origin": "own",
                "source": {"type": "task", "id": task["id"], "project_id": task["project_id"], "label": task["title"]},
                **({"change": json.loads(row["change_json"])} if row["change_json"] else {})}

    def _membership_view(self, row, uow):
        table = uow.repository("data_tables", project_id=row["project_id"]).get(row["item_id"])
        return {"id": row["_key"], "kind": "crm_membership", "occurred_at": row["created_at"], "recorded_at": row["created_at"],
                "actor": self._actor(row["recorder_id"], uow), "summary": row["body"], "origin": "crm_membership",
                "source": {"type": "table", "id": row["item_id"], "project_id": row["project_id"], **({"label": table["title"]} if table else {})},
                "change": json.loads(row["change_json"])}

    # Reading

    @staticmethod
    def _position(args, binding):
        """The position that the cursor stands after and the cutoff of the first page, or two None."""
        if not args.get("cursor"):
            return None, None
        try:
            given = json.loads(base64.urlsafe_b64decode(args["cursor"].encode("ascii")))
            (at, key), as_of = given["after"], given["as_of"]
            if given["binding"] != binding or not isinstance(as_of, str):
                raise ValueError
        except (ValueError, TypeError, KeyError) as exc:
            raise DomainError("validation_error", "Invalid or differently scoped activity cursor") from exc
        return (at, key), as_of

    def local(self, ctx, task_id, args, uow):
        """A page of all activity, the newest first. What is recorded after ``as_of``, the time of the first page, stays out of the later
        ones, even when it happened before."""
        project_id = None if task_namespace(ctx, args) == "global" else ctx.project_id
        reference = record_ref(project_id, task_id)
        task = self.crm.access.require(ctx, reference, uow)
        binding = canonical_hash({"operation": "crm_local_activity", "record": reference})
        after, begun = self._position(args, binding)
        require(begun is None or args.get("as_of") in (None, begun), "The cursor already fixes the cutoff of this browsing session")
        as_of, limit = begun or args.get("as_of") or timestamp(self.crm.clock), min(args.get("limit", 50), PAGE_MAXIMUM)
        of_task = [project_id, task_id, as_of]
        found = [(partial(self._own_view, task), row) for row in _newest(
            uow, "thread_messages WHERE project_id IS ? AND item_type='task' AND item_id=? AND created_at<=?", of_task,
            "created_at", _key("kind"), after, limit + 1)]
        found += [(self._recorded_view, row) for row in _newest(
            uow, "crm_activity_events WHERE project_id IS ? AND task_id=? AND recorded_at<=?", of_task, "occurred_at", _key("kind"),
            after, limit + 1)]
        found += [(self._membership_view, row) for row in islice(self._memberships(ctx, project_id, task_id, as_of, after, uow), limit + 1)]
        found.sort(key=lambda item: (item[1]["_at"], item[1]["_key"]), reverse=True)
        cursor, page = None, found[:limit]
        if len(found) > limit:
            last = page[-1][1]
            cursor = base64.urlsafe_b64encode(canonical_bytes(
                {"binding": binding, "after": [last["_at"], last["_key"]], "as_of": as_of})).decode()
        return {"items": [view(row, uow) for view, row in page], "next_cursor": cursor, "as_of": as_of}

    def _memberships(self, ctx, project_id, task_id, as_of, after, uow):
        """The changes of the entries of the Task, the newest first, from the Tables that the reader may read. A development names the Task
        by the scope it had then, so each stay of the Task is looked for in its own time."""
        reader, stays = Reader(self.crm, ctx, uow), journey_spans(uow, project_id, task_id)
        in_stay = " OR ".join(["(json_extract(change_json,'$.record.project_id') IS ? AND created_at>=? AND created_at<=?)"] * len(stays))
        source = ("thread_messages WHERE item_type='table' AND kind='system' AND json_extract(change_json,'$.record.id')=? "
                  f"AND ({in_stay}) AND created_at<=?")
        values = [task_id, *(value for scope, since, until in stays for value in (scope, since, until or as_of)), as_of]
        batch = [None] * BATCH
        while len(batch) == BATCH:
            batch = _newest(uow, source, values, "created_at", _key("'crm_membership'"), after, BATCH)
            yield from (row for row in batch if reader.reads_discussion(row["project_id"]))
            after = batch and (batch[-1]["_at"], batch[-1]["_key"])
