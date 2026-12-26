from __future__ import annotations

import json
import re

from qorqut_agentic.behavior.tool_help import text as instruction_text

from qorqut_operations import local_time
from qorqut_operations.application.catalog import CatalogContribution
from qorqut_operations.application.plans import (DATE, IDENTITY, PAGE, TEXT, UNSET, UUID, PlanBuilder, apply_records, bad_cursor,
                                                 cursor_after, page_position, ref, require_revision, schema, utc_clock)
from qorqut_operations.application.registry import CatalogEntry, OperationDescriptor
from qorqut_operations.contracts import DomainError, plain
from qorqut_operations.conversations import SUMMARY, participants
from qorqut_operations.discussion.follows import ThreadItem, auto_follow, can_follow, follow_state, plan_follow
from qorqut_operations.discussion.threads import (BODY, RELAY, DiscussionReferences, attach_event, attribution, message_view,
                                                  plan_comment, read_messages)
from qorqut_operations.near_spelling import HELP, PLACES, near_spellings, stands
from qorqut_operations.project_lifecycle import active_project_ids
from qorqut_operations.records.locate import marks, namespace
from qorqut_operations.storage.assembly import require
from qorqut_operations.storage.repositories import decode_row
from qorqut_operations.tags.catalog import LABELS_SCHEMA, distinct_labels, item_labels, label_key
from qorqut_operations.team_channel import reject_owner_team_write
from . import models, scope as rules
from .lookup import ActionLookup
from .schema import CATEGORIES, ORIGINS
from .writer import announce, change_action, new_action, occurrence_columns, settle

ACTION_ENTRIES = (
    *(CatalogEntry(name, False, "read") for name in ("actions_list", "actions_get", "actions_config_get", "actions_thread_get")),
    *(CatalogEntry(name, True, "records") for name in ("actions_record", "actions_correct", "actions_withdraw", "actions_comment")),
    CatalogEntry("actions_follow", False, "records"))
# A search reads this many of the newest Actions, and the older ones only when it finds nothing there.
SEARCH_WINDOW = 20_000
OLDER, NOT_OLDER = "({}) < (?,?,?,?)", "({}) >= (?,?,?,?)"
WITHDRAWN = "Withdrawn Actions retain history; later activity requires a new Action"


def _searching(args):
    return "query" in args or "target" in args


def _reports_another(ctx, args):
    return args.get("relay") is not None or args.get("performed_by") not in (None, ctx.principal_id)


def _is_position(value):
    return len(value) == 4 and all(isinstance(part, (str, int)) for part in value)


def _item(row):
    return ThreadItem(row["project_id"], "action", row["id"])


def _directory(uow, table, columns, identities):
    identities = sorted({*identities} - {None, ""})
    return {row["id"]: dict(row) for row in uow.connection.execute(
        f"SELECT id, {columns} FROM {table} WHERE id IN {marks(identities)}", identities)}


class ActionOperations:
    # Newest first. An Action whose hour is unknown comes after those of its day with one; its stored time means nothing.
    ORDER_COLUMNS = ("COALESCE(a.occurred_date,'')", "CASE WHEN a.time_precision='day' THEN 0 ELSE 1 END",
                     "CASE WHEN a.time_precision='day' THEN '' ELSE COALESCE(a.occurred_at,'') END", "a.id")
    _COLUMNS = ", ".join(ORDER_COLUMNS)
    _SORTS = ", ".join(f"{column} AS sort_{index}" for index, column in enumerate(ORDER_COLUMNS))
    _NEWEST_FIRST = " ORDER BY " + ", ".join(column + " DESC" for column in ORDER_COLUMNS)

    def __init__(self, application, references: DiscussionReferences, *, tasks, on_revision, clock=utc_clock):
        """``tasks`` is the Task service; ``on_revision``: see ``writer.settle``."""
        require(isinstance(references, DiscussionReferences),
                "Action discussions need the note references of the Task service (note_references())")
        require(callable(getattr(getattr(tasks, "lookup", None), "find", None)),
                "Actions need the Task service, whose lookup finds the Task an Action links")
        require(callable(clock), "The action clock is a callable returning an aware timestamp")
        require(callable(on_revision), "Actions need a revision admission callable on_revision(ctx, exact_revision, uow) -> input_id")
        self.application, self.references, self.clock = application, references, clock
        self.tasks, self.on_revision = tasks, on_revision

    def contribution(self) -> CatalogContribution:
        return CatalogContribution("actions", ACTION_ENTRIES, self.descriptors())

    def descriptors(self):
        common = {"scope_kinds": frozenset({"project", "global"}), "global_capability": "read_global_context",
                  "resolve_namespace": lambda ctx, args: namespace(rules.recording_project(ctx))}
        named, words = {"action_id": IDENTITY}, {"type": "string", "minLength": 1, "maxLength": 2000}

        def several(values):
            return {"type": "array", "items": {"enum": [*values]}, "uniqueItems": True, "maxItems": 4}

        def read(name, properties, required, description):
            return OperationDescriptor(name, schema(properties, required), **common, effect_kind="read", supports_signoff=False,
                                       description=description, read=lambda ctx, args, options, uow: self.read(name, ctx, args, uow))

        def change(name, properties, required, description, prepare, apply=self.apply, validate=self.validate_change, **more):
            located = {"resolve_namespace": lambda ctx, args: namespace(ctx.project_id), "locate_scope": ActionLookup()}
            return OperationDescriptor(name, schema(properties, required), description=description, prepare=prepare, apply=apply,
                                       validate_targets=validate, **{**common, **located, **more})

        project_ids = {"type": "array", "items": UUID, "maxItems": 50, "uniqueItems": True}
        details = {"tags": LABELS_SCHEMA, "related_objects": models.RELATED_OBJECTS, "evidence": models.EVIDENCE, "rationale": TEXT}
        return (
            read("actions_list", {
                **PAGE, "since": DATE, "until": DATE, "project": UUID, "performer": UUID, "tags": LABELS_SCHEMA,
                "categories": several((*CATEGORIES, "unclassified")), "origins": several(ORIGINS), "include_withdrawn": {"type": "boolean"},
                "query": words, "target": words, "search_cursor": words}, (),
                 instruction_text("operations-list-authorized-completed-actions-by-occurrence-newest-first") + models.SHARING
                 + " Query searches action text; target matches visible refs and related object values exactly. "
                   "Pass search_cursor to search further back. " + HELP),
            read("actions_get", {**named, "revision": {"type": "integer", "minimum": 1}}, ("action_id",),
                 "Read one authorized action by action_id (its current state, or an exact earlier revision with revision). "
                 "Unauthorized or unknown actions are not found. " + models.SHARING),
            read("actions_config_get", {}, (), "Categories, the 20-word agent rule, the installation time convention "
                 "(timezone, current local date/hour and server instant) and your allowed/default action scope."),
            read("actions_thread_get", {**PAGE, **named}, ("action_id",),
                 instruction_text("operations-read-one-bounded-page-of-an-authorized-action") + models.SHARING),
            change("actions_record", {
                "text": TEXT, "category": {"enum": [*CATEGORIES]}, "project_ids": project_ids, "real_time": local_time.REAL_TIME_SCHEMA,
                "task_id": IDENTITY, "performed_by": UUID, "relay": RELAY, **details}, ("text",),
                   instruction_text("operations-record-one-atomic-completed-result-not-a-task") + models.SHARING,
                   self.prepare_record, validate=self.validate_record, locate_scope=None, resolve_namespace=common["resolve_namespace"]),
            change("actions_correct", {
                **named, "text": TEXT, "category": {"anyOf": [{"enum": [*CATEGORIES]}, {"type": "null"}]}, "project_ids": project_ids,
                "real_time": {"anyOf": [local_time.REAL_TIME_SCHEMA, {"type": "null"}]}, **details}, ("action_id",),
                   instruction_text("operations-correct-an-action-you-recorded-the-installation-owner"), self.prepare_correct),
            change("actions_withdraw", {**named, "rationale": TEXT}, ("action_id",),
                   instruction_text("operations-withdraw-an-action-you-recorded-the-installation-owner"), self.prepare_withdraw),
            change("actions_comment", {
                **named, "text": BODY, "summary": SUMMARY, "note_refs": self.references.schema, "relay": RELAY, "rationale": TEXT},
                   ("action_id", "text"), instruction_text("operations-add-a-comment-to-an-action-s-discussion"),
                   self.prepare_comment, self.apply_comment, self.validate_comment),
            change("actions_follow", {**named, "following": {"type": "boolean"}}, ("action_id", "following"),
                   instruction_text("operations-follow-or-unfollow-an-action-for-yourself-the"),
                   self.prepare_follow, self.apply_follow, None, supports_signoff=False))

    def occurrence(self, builder, real_time):
        return local_time.recorded_time(builder.at) if real_time is None else local_time.parse_real_time(real_time, self.clock)

    find = staticmethod(rules.find)

    def linked_task(self, ctx, uow, args):
        """The Task that ``task_id`` names: one of the caller's project, or for who records in Global one anywhere in their reach."""
        task_id = args.get("task_id")
        if not task_id:
            return None
        project_id, problem = rules.recording_project(ctx), "Linked task does not exist in this action's workspace"
        if project_id is None:
            task_id, places = self.tasks.lookup.find(ctx, uow, task_id)
            if places:
                return uow.repository("tasks", project_id=places[0]["project_id"]).get(task_id, required=True)
            problem = "Linked task does not exist, or is in a project outside your reach"
        elif task := uow.repository("tasks", project_id=project_id).get(task_id):
            return task
        raise models.invalid(problem, task_id="not found")

    def classified(self, ctx, uow, args):
        """The category, projects and linked Task of a record."""
        task, given = self.linked_task(ctx, uow, args), (args.get("category"), args.get("project_ids"))
        if task is not None and rules.recording_project(ctx) is None:
            given = rules.classification_from_task(*given, task["project_id"])
        return *rules.classify(ctx, uow, *given), task

    def prepare_record(self, ctx, args, options, uow):
        rules.reader_scope(ctx, uow)
        origin = models.origin_for(ctx)
        if origin == "automatic":
            raise DomainError("forbidden", "Only the owner and registered agents record actions directly")
        models.validate_text(args["text"], origin)
        category, projects, task = self.classified(ctx, uow, args)
        builder = PlanBuilder(ctx, "actions_record", args, "Record action", clock=self.clock)
        refs, performer, provenance = dict(args.get("evidence", {})), UNSET, {"via": "actions_record"}
        if task is not None:
            builder.expect(ref("tasks", task["id"], task["project_id"]), task)
            refs["task"] = task["id"]
        if _reports_another(ctx, args):
            performer, provenance["relay"] = self.reported_performer(ctx, args, uow)
            refs["reported_performer"] = performer
        new_action(builder, uow, text=args["text"], category=category, projects=projects, origin=origin, refs=refs,
                   occurrence=self.occurrence(builder, args.get("real_time")), tags=args.get("tags", ()),
                   related=args.get("related_objects", ()), performer=performer, provenance=provenance)
        builder.effects.append("Records the action; it reaches Context with the day's other Actions in the daily Action digest.")
        return builder.build()

    def validate_record(self, ctx, plan, uow):
        rules.reader_scope(ctx, uow)
        self.classified(ctx, uow, plan.arguments)
        if _reports_another(ctx, plan.arguments):
            self.reported_performer(ctx, plan.arguments, uow)

    @staticmethod
    def reported_performer(ctx, args, uow):
        relay = args.get("relay") or {}
        if relay.get("kind") not in ("explicit_owner_statement", "agent_report"):
            raise models.invalid("Recording another performer's completed work requires their explicit statement or report")
        performer, reported = attribution(ctx, uow, relay)
        if args.get("performed_by", performer) != performer:
            raise models.invalid("performed_by must match the reported speaker")
        return performer, reported

    def target(self, ctx, uow, args, options):
        _, row = rules.readable(ctx, uow, args["action_id"])
        if not rules.may_change(ctx, uow, row):
            raise DomainError("forbidden", "Only the original recorder, owner or configured coordinator can change an accessible "
                              "Action in its owning scope")
        require_revision(row, options.expected_revision)
        if row["withdrawn"]:
            raise DomainError("invalid_transition", WITHDRAWN)
        return row

    def prepare_correct(self, ctx, args, options, uow):
        row = self.target(ctx, uow, args, options)
        builder = PlanBuilder(ctx, "actions_correct", args, "Correct action", clock=self.clock)
        category = args.get("category", row["category"])
        linked = rules.links(uow, row["id"]) if category == "project-operational" else []
        category, projects = rules.classify(ctx, uow, category, args.get("project_ids", linked))
        changes = {"category": category}
        if "text" in args:
            changes["action_text"] = models.validate_text(args["text"], models.origin_for(ctx))
        if "real_time" in args:
            given = args["real_time"]
            changes |= occurrence_columns(local_time.recorded_time(row["created_at"]) if given is None
                                          else local_time.parse_real_time(given, self.clock))
        if "evidence" in args:
            changes["refs_json"] = {**{key: value for key, value in row["refs_json"].items() if key not in models.EVIDENCE_KEYS},
                                    **args["evidence"]}
        if "related_objects" in args:
            changes["related_objects_json"] = models.related_objects(args["related_objects"])
        change_action(builder, uow, row, operation="edit", changes=changes, projects=projects, tags=args.get("tags"),
                      provenance={"via": "actions_correct"})
        builder.effects.append("Corrects the action as its next immutable revision; the next daily Action digest carries the correction.")
        return builder.build()

    def prepare_withdraw(self, ctx, args, options, uow):
        row = self.target(ctx, uow, args, options)
        builder = PlanBuilder(ctx, "actions_withdraw", args, "Withdraw action", clock=self.clock)
        change_action(builder, uow, row, operation="remove", changes={"withdrawn": 1}, provenance={"via": "actions_withdraw"})
        builder.effects.append("Withdraws the action; its history stays and the next daily Action digest carries the withdrawal.")
        return builder.build()

    def validate_change(self, ctx, plan, uow):
        scope, row = rules.reader_scope(ctx, uow), self.find(uow, plan.arguments["action_id"])
        linked = {*rules.links(uow, row["id"])} if row else set()
        if row is None or not rules.visible(scope, row, linked) or not rules.may_change(ctx, uow, row) or row["withdrawn"]:
            raise DomainError("forbidden", "The action can no longer be changed by this caller")
        if plan.operation_name != "actions_correct":
            return
        category = row["category"]
        for change in plan.changes:
            if change.resource.resource_type == "action_logs":
                category = change.values.get("category", category)
            elif change.resource.resource_type == "action_projects":
                project = {json.loads(change.resource.resource_id)["project_id"]}
                linked = linked - project if change.action == "delete" else linked | project
        rules.classify(ctx, uow, category, sorted(linked))

    def apply(self, ctx, plan, uow):
        apply_records(ctx, plan, uow)
        done, *_ = settle(ctx, plan, uow, on_revision=self.on_revision)
        queued = {} if done["input_id"] is None else {"context_input_id": done["input_id"]}
        return {"action": self.view(ctx, uow, self.find(uow, done["action_id"]), rules.reader_scope(ctx, uow)),
                "revision": done["revision"], **queued, **self.time_view()}

    def _in_own_scope(self, ctx, uow, args, purpose):
        """A project that only reads an Action through a link takes no part in it."""
        _, row = rules.readable(ctx, uow, args["action_id"])
        if row["project_id"] != ctx.project_id or not can_follow(uow, _item(row), ctx.principal_id):
            raise DomainError("forbidden", f"Only an active participant of an action's owning namespace can {purpose} it")
        return row, _item(row)

    def commentable(self, ctx, uow, args):
        return self._in_own_scope(ctx, uow, args, "discuss")

    def prepare_comment(self, ctx, args, options, uow):
        row, item = self.commentable(ctx, uow, args)
        builder = PlanBuilder(ctx, "actions_comment", args, "Comment on action", clock=self.clock)
        builder.expect(ref("action_logs", row["id"], row["project_id"]), row)
        plan_comment(ctx, uow, builder, item, note=args["text"], summary=args.get("summary"), refs=args.get("note_refs", []),
                     relay=args.get("relay"), resolve=lambda refs: self.references.resolve(ctx, refs, uow, builder),
                     guard=lambda: reject_owner_team_write(ctx, uow, "actions_comment"))
        builder.effects.append("Adds a comment to the action's discussion. The action, its revisions and the Context queue are unchanged.")
        return builder.build()

    def validate_comment(self, ctx, plan, uow):
        self.commentable(ctx, uow, plan.arguments)
        self.references.resolve(ctx, plan.arguments.get("note_refs", ()), uow, strict=True)

    def apply_comment(self, ctx, plan, uow):
        comment, = (plain(change.values) for change in plan.changes if change.resource.resource_type == "thread_messages")
        apply_records(ctx, plan, uow)
        row = self.find(uow, plan.arguments["action_id"])
        item, recorder, author = _item(row), comment["recorder_id"], comment["author_id"]
        auto_follow(uow, item, [recorder], "commenter")
        if author != recorder:
            auto_follow(uow, item, [author], "represented")
        event = announce(ctx, uow, row, "note_added")
        if event is not None:
            attach_event(uow, item, [comment["id"]], event)
        stored = uow.connection.execute("SELECT * FROM thread_messages WHERE project_id IS ? AND id=?",
                                        (row["project_id"], comment["id"])).fetchone()
        return {"action_id": row["id"], "thread_id": item.thread_id,
                "message": message_view(stored, uow, self.references.message(ctx, uow))}

    def prepare_follow(self, ctx, arguments, options, uow):
        row, _ = self._in_own_scope(ctx, uow, arguments, "follow")
        following = arguments["following"]
        builder = PlanBuilder(ctx, "actions_follow", arguments, "Follow action" if following else "Unfollow action", clock=self.clock)
        builder.expect(ref("action_logs", row["id"], row["project_id"]), row)
        plan_follow(builder, uow, _item(row), following)
        builder.effects.append("Changes only your own optional subscription to this action's updates.")
        return builder.build()

    def apply_follow(self, ctx, plan, uow):
        apply_records(ctx, plan, uow)
        row = self.find(uow, plan.arguments["action_id"])
        return {"action_id": row["id"], **follow_state(uow, _item(row), ctx.principal_id)}

    def time_view(self):
        return {"timezone": local_time.current_timezone(), "now": local_time.now_view(self.clock)}

    @staticmethod
    def filters(args):
        """``(argument, condition on action_logs a, its parameters)`` for each filter in force."""
        found = []
        for name, condition in (
                ("project", "EXISTS (SELECT 1 FROM action_projects f WHERE f.action_id=a.id AND f.project_id=?)"),
                ("since", "COALESCE(a.occurred_date,'') >= ?"),
                ("until", "(a.occurred_date IS NOT NULL AND a.occurred_date <= ?)")):
            if args.get(name):
                found.append((name, condition, [args[name]]))
        if args.get("categories"):
            named = [value for value in args["categories"] if value != "unclassified"]
            unknown = " OR a.category IS NULL" if len(named) < len(args["categories"]) else ""
            found.append(("categories", f"(a.category IN {marks(named)}{unknown})", named))
        if args.get("origins"):
            found.append(("origins", f"a.origin IN {marks(args['origins'])}", [*args["origins"]]))
        if args.get("performer"):
            found.append(("performer", "COALESCE(a.performed_by, a.recorded_by) = ?", [args["performer"]]))
        if not args.get("include_withdrawn"):
            found.append(("include_withdrawn", "a.withdrawn=0", []))
        tagged = ("EXISTS (SELECT 1 FROM item_tags i JOIN tags t ON t.id=i.tag_id WHERE i.project_id IS a.project_id "
                  "AND i.item_type='action' AND i.item_id=a.id AND t.label_key=?)")
        return found + [("tags", tagged, [label_key(label)]) for label in distinct_labels(args.get("tags", ()))]

    @staticmethod
    def matching(scope, args):
        """The conditions of a search and their parameters. A target is looked for only where the reader sees the evidence."""
        where, parameters = [], []
        if "target" in args:
            if scope["kind"] != "owner":
                allowed = sorted(scope["projects"])
                evidence = f"a.project_id IN {marks(allowed)}"
                parameters += allowed
                if scope["global_storage"]:
                    evidence += (" OR a.project_id IS NULL AND NOT EXISTS (SELECT 1 FROM action_projects ep "
                                 f"WHERE ep.action_id=a.id AND ep.project_id NOT IN {marks(allowed)})")
                    parameters += allowed
                where.append(f"({evidence})")
            held = "EXISTS (SELECT 1 FROM json_tree(a.{}) t WHERE t.type='text' AND t.value=?)"
            where.append(f"({held.format('refs_json')} OR {held.format('related_objects_json')})")
            parameters += [args["target"]] * 2
        words = args.get("query", "").split()
        return ([*where, *["instr(qorqut_casefold(a.action_text), ?) > 0"] * len(words)],
                [*parameters, *(word.casefold() for word in words)])

    def query_page(self, uow, scope, args, after, limit, search_after=None, search_binding=None):
        """Up to ``limit + 1`` of ``(row, its sort key)``, whether the search left older Actions out, and the cursor to search them."""
        older, not_older = OLDER.format(self._COLUMNS), NOT_OLDER.format(self._COLUMNS)
        allowed, parameters = rules.visible_sql(scope)
        where, parameters, end = [allowed], [*parameters], None

        def add(conditions, values):
            where.extend(conditions)
            parameters.extend(values)

        def select(columns, conditions, values, count):
            return uow.connection.execute(f"SELECT {columns} FROM action_logs a WHERE {' AND '.join([*where, *conditions])}"
                                          f"{self._NEWEST_FIRST} LIMIT {count}", [*parameters, *values])

        for _, condition, values in self.filters(args):
            add([condition], values)
        if _searching(args):
            if search_after is not None:
                add([older], search_after)
            end = select(self._SORTS, (), [SEARCH_WINDOW - 1], "1 OFFSET ?").fetchone()
            add(*self.matching(scope, args))
        if after is not None:
            if not _is_position(after):
                raise bad_cursor()
            add([older], after)
        columns, end = f"a.*, {self._SORTS}", end and [*end]
        found = select(columns, [not_older] if end else (), [*(end or ()), limit + 1], "?").fetchall()
        capped = bool(end and found)
        if end and not found:
            found = select(columns, [older], [*end, limit + 1], "?").fetchall()
        rows = [decode_row(row) for row in found]
        return ([(row, [row.pop(f"sort_{index}") for index in range(4)]) for row in rows],
                capped, cursor_after(search_binding, end) if capped else None)

    def search_hints(self, uow, scope, args, selected):
        """For a search that found nothing, or the asked words only inside other words: what is spelled alike among the texts that the
        reader may see (``near_spellings``), and how many matches the filters hide (``left_out``)."""
        asked = [word for word in re.findall(r"[^\W_]+", args.get("query", "")) if word.isalpha()]

        def absent(words, rows):
            return [word for word in words if not any(stands(word, row["action_text"]) for row in rows)]

        words = absent(asked, selected)
        if selected and not words:
            return {}
        filters, (matching, values) = self.filters(args), self.matching(scope, args)
        allowed, parameters = rules.visible_sql(scope)
        passes = "".join(f", ({condition}) AS passes_{index}" for index, (_, condition, _) in enumerate(filters))
        rows = uow.connection.execute(
            "SELECT a.id, a.action_text, COALESCE(a.occurred_date,'') AS day, COALESCE(a.category,'unclassified') AS category, a.origin, "
            f"({' AND '.join(['1', *matching])}) AS matches{passes} FROM action_logs a WHERE {allowed}{self._NEWEST_FIRST}",
            [*values, *(value for *_, given in filters for value in given), *parameters]).fetchall()
        first, elsewhere, filtered, hidden, hiding = [], [], [], [], {}
        for row in rows:
            missed = dict.fromkeys(name for index, (name, *_) in enumerate(filters) if not row[f"passes_{index}"])
            (filtered if missed.keys() - {"project"} else elsewhere if missed else first).append(row)
            if missed and row["matches"]:
                inside = bool(absent(asked, [row]))
                if not (selected and inside):
                    hidden.append((inside, row))
                    hiding |= missed
        hints, near = {}, None
        for compared in (first + elsewhere, filtered):
            near = near or words and near_spellings(" ".join(words), ((row["id"], row["action_text"]) for row in compared))
            words = absent(words, compared)
        if near:
            places = self.places(uow, scope, [place for word in near["words"] for place in word["in"]])
            hints["near_spellings"] = {**near, "words": [{**word, "in": [places[place] for place in word["in"]]} for word in near["words"]]}
        if hidden:
            days, categories, origins = ({row[column] for _, row in hidden} for column in ("day", "category", "origin"))
            # No range of days holds an Action without a day.
            days = {} if "" in days else {"since": min(days), "until": max(days)}
            show = {**days, "categories": sorted(categories), "origins": sorted(origins), "include_withdrawn": True}
            change, drop = {name: show[name] for name in hiding if name in show}, [name for name in hiding if name not in show]
            nearest = [row["id"] for _, row in sorted(hidden, key=lambda entry: entry[0])[:PLACES]]
            hints["left_out"] = [{"why": "hidden by " + " and ".join(hiding), "matches": len(hidden),
                                  **({"with": change} if change else {}), **({"without": drop} if drop else {}),
                                  "in": [*self.places(uow, scope, nearest).values()]}]
        return hints

    def places(self, uow, scope, identities):
        linked = self._linked(uow, identities)
        shown = {identity: rules.shown_projects(scope, linked[identity]) for identity in identities}
        names = self.projects(uow, [project for projects in shown.values() for project in projects])
        texts = _directory(uow, "action_logs", "action_text", identities)
        return {identity: {"id": identity, "title": models.one_line(texts[identity]["action_text"]),
                           "projects": [{"id": project, "name": names[project]["name"]} for project in shown[identity]]}
                for identity in identities}

    @staticmethod
    def _linked(uow, identities):
        """The projects of each Action, in order."""
        found = {identity: [] for identity in identities}
        for action, project in uow.connection.execute("SELECT action_id, project_id FROM action_projects WHERE action_id IN "
                                                      f"{marks(found)} ORDER BY project_id", [*found]):
            found[action].append(project)
        return found

    @staticmethod
    def principals(uow, identities):
        return _directory(uow, "principals", "kind, display_name AS name", identities)

    @staticmethod
    def projects(uow, identities):
        return _directory(uow, "projects", "slug, name", identities)

    def view(self, ctx, uow, row, scope, *, row_links=None, people=None, names=None):
        """The Action as the reader may see it. The keywords spare a list the queries for each row."""
        row_links = rules.links(uow, row["id"]) if row_links is None else row_links
        shown, performer, recorder = rules.shown_projects(scope, row_links), row["performed_by"], row["recorded_by"]
        people = self.principals(uow, (performer, recorder)) if people is None else people
        names = self.projects(uow, shown) if names is None else names
        disclosed, precision = rules.evidence_visible(scope, row, row_links), row["time_precision"]
        occurred = {"date": row["occurred_date"], "hour": None if precision == "day" else row["occurred_hour"],
                    "precision": precision, "time_zone": row["time_zone"]}
        if precision == "instant":
            occurred["instant"] = row["occurred_at"]
        return {"action_id": row["id"], "text": row["action_text"], "summary": models.one_line(row["action_text"]),
                "category": row["category"], "projects": [names.get(project, {"id": project}) for project in shown],
                "performed_by": people.get(performer), "recorded_by": people.get(recorder),
                "attribution": "performed" if performer else "recorded", "origin": row["origin"], "occurred": occurred,
                "recorded_at": row["created_at"], "updated_at": row["updated_at"], "revision": row["revision"],
                "withdrawn": bool(row["withdrawn"]),
                "can_change": not row["withdrawn"] and rules.may_change(ctx, uow, row) and rules.visible(scope, row, row_links),
                "tags": item_labels(uow, row["project_id"], "action", row["id"]) if disclosed else [],
                "related_objects": row["related_objects_json"] if disclosed else [], "refs": row["refs_json"] if disclosed else {},
                "project_id": row["project_id"] if disclosed else None}

    def revision_view(self, uow, row, scope, revision):
        stored = uow.repository("action_revisions", project_id=row["project_id"]).get({"action_id": row["id"], "revision": revision})
        if stored is None:
            raise DomainError("not_found", "Action revision does not exist")
        disclosed = rules.evidence_visible(scope, row, rules.links(uow, row["id"]))
        state, people = stored["snapshot_json"], self.principals(uow, (stored["performed_by"], stored["recorded_by"]))
        return {"action_id": row["id"], "revision": revision, "operation": stored["operation"],
                **{name: state[name] for name in ("text", "category", "origin")},
                "project_ids": rules.shown_projects(scope, state["project_ids"]),
                "tags": [tag["name"] for tag in state["tag_snapshots"]] if disclosed else [],
                "related_objects": state["related_objects"] if disclosed else [], "refs": state["refs"] if disclosed else {},
                "occurred": state["occurred"], "withdrawn": state["withdrawn"],
                "recorded_by": people.get(stored["recorded_by"]), "performed_by": people.get(stored["performed_by"]),
                "recorded_at": stored["created_at"]}

    def read(self, operation, ctx, args, uow):
        if operation == "actions_config_get":
            return self.config_view(ctx, uow, rules.reader_scope(ctx, uow))
        if operation == "actions_list":
            return self._list(ctx, args, uow, rules.reader_scope(ctx, uow))
        scope, row = rules.readable(ctx, uow, args["action_id"])
        if operation == "actions_get":
            shown = self.revision_view(uow, row, scope, args["revision"]) if "revision" in args else self.view(ctx, uow, row, scope)
            return {"action": shown, **self.time_view()}
        history = read_messages(uow, _item(row), args, operation, ctx.principal_id, resolve_refs=self.references.message(ctx, uow))
        people = {row["recorded_by"], row["performed_by"], *(message["created_by"] for message in history["messages"])}
        return {**history, "action_id": row["id"], "participants": participants(uow, people)}

    def _list(self, ctx, args, uow, scope):
        operation, project, searching = "actions_list", args.get("project"), _searching(args)
        if project is not None and not rules.shown_projects(scope, [project]):
            raise DomainError("forbidden", "Project is outside your action scope")
        if "search_cursor" in args and not searching:
            raise models.invalid("search_cursor requires a search filter")
        reader = ":".join((ctx.principal_id, scope["kind"], ",".join(sorted(scope["projects"]))))
        search = {name: value for name, value in args.items() if name not in ("cursor", "search_cursor")}
        search_binding, search_after = page_position({**search, "cursor": args.get("search_cursor")}, reader, operation + ":search")
        if search_after is not None and not _is_position(search_after):
            raise models.invalid("Invalid search cursor position")
        binding, after = page_position(args, reader, operation)
        limit = args.get("limit", 50)
        found, capped, search_cursor = self.query_page(uow, scope, args, after, limit, search_after, search_binding)
        selected = [row for row, _ in found[:limit]]
        linked = self._linked(uow, [row["id"] for row in selected])
        people = self.principals(uow, [row[side] for row in selected for side in ("performed_by", "recorded_by")])
        names = self.projects(uow, [project for projects in linked.values() for project in projects])
        result = {"actions": [self.view(ctx, uow, row, scope, row_links=linked[row["id"]], people=people, names=names) for row in selected],
                  "next_cursor": cursor_after(binding, found[limit - 1][1]) if len(found) > limit else None}
        if searching:
            result |= {"search_capped": capped, "search_cursor": search_cursor}
            if not args.keys() & {"cursor", "search_cursor"}:
                result |= self.search_hints(uow, scope, args, selected)
        return {**result, **self.time_view()}

    def config_view(self, ctx, uow, scope):
        kind, own = scope["kind"], sorted(scope["projects"]) if scope["kind"] == "project" else []
        directory = self.projects(uow, scope["projects"] & active_project_ids(uow.connection))
        allowed = {"project": ["project-operational"], "ecosystem": [*rules.AGENT_CATEGORIES], "owner": [*CATEGORIES, None]}[kind]
        return {"categories": [{"id": category, "label": category} for category in CATEGORIES],
                "unclassified": "Unclassified (no category) is available for owner capture only",
                "agent_word_limit": models.AGENT_WORD_LIMIT, "text_max_characters": models.TEXT_LIMIT,
                "real_time": {"formats": ["YYYY-MM-DD", "YYYY-MM-DDTHH"], "zone": local_time.current_timezone(),
                              "omitted": "now (server clock)", "future": "rejected", "nonexistent_hour": "rejected",
                              "repeated_hour": "first occurrence"},
                "sharing": models.SHARING, "tags": {"source": "catalog", "operation": "tags_list"},
                "scope": {"kind": kind, "allowed_categories": allowed, "default_category": allowed[0] if own else None,
                          "category_required": kind == "ecosystem", "default_project_ids": own,
                          "projects": sorted(directory.values(), key=lambda item: (item["name"] or "", item["id"])),
                          "can_change_own": True, "owner": kind == "owner"},
                **self.time_view()}
