import base64
import json
from dataclasses import replace

from qorqut_agentic.behavior.tool_help import text as instruction_text
from qorqut_operations.application import OperationDescriptor
from qorqut_operations.application.plans import (IDENTITY, PAGE, TEXT, UUID, apply_records, page, page_position, prepare_job,
                                                 require_revision, rows, schema)
from qorqut_operations.contracts import DomainError, canonical_bytes, plain
from qorqut_operations.documents.operations import append_plan

from . import legacy, validation
from .analysis import BUCKETS, SCOPES, TAGS, LearnError, validate_edit, validate_item
from .intake import snapshot as intake_snapshot
from .reconciliation import supersession_supported
from .review import LearningReview
from .scope import SCOPE, learning_lookup, located, namespace, plan_builder, require_global
from .shared import STATES, reasoning_projection, record_history

INTAKES = ("learnings_review", "learnings_edit", "learnings_decide")


def _text(maximum, help_text=None, minimum=0, **more):
    return {"type": "string", **({"minLength": minimum} if minimum else {}), "maxLength": maximum, **more,
            **({"description": instruction_text(help_text)} if help_text else {})}


FILTERS = {"scope": {"enum": list(SCOPES)}, "bucket": {"enum": list(BUCKETS)}, "tag": {"enum": list(TAGS)}}
EXTRACT_ARGUMENTS = schema({
    "max_usd": {"type": "number", "exclusiveMinimum": 0, "maximum": 100},
    "supersession_mode": {"enum": ["preview", "apply"], "description": instruction_text(
        "operations-preview-cross-day-unresolved-replacements-or-automatically-reject")},
    "passes": {"type": "integer", "minimum": 1, "maximum": 5}, "max_sessions": {"type": "integer", "minimum": 1, "maximum": 100},
    "agent_id": UUID, "retry_failed": {"type": "boolean", "description": instruction_text(
        "operations-explicitly-retry-paused-global-transcript-snapshots-normal-routines")}})


def _invalid(message):
    return DomainError("validation_error", message)


def _conflict(message):
    return DomainError("revision_conflict", message)


def _claim(ctx, uow, learning_id):
    """The claim of an unfinished operation on the learning."""
    return uow.repository("resource_claims").get({
        "target_namespace": namespace(ctx), "resource_type": "learning_candidates", "resource_id": learning_id})


def _touched(ctx, uow, row, decision):
    """Whether anybody decided, worked on, filed or is changing the learning."""
    return bool(decision or row.get("work_state") or row.get("filing_json") or _claim(ctx, uow, row["id"]))


class LearningOperations(LearningReview):
    def __init__(self, application, programs, authority=None, *, documents=None):
        self.app, self.programs, self.authority, self.documents = application, programs, authority, documents

    @staticmethod
    def item(row, decision=None):
        """The learning as it holds now: the candidate with its decision's edits and state."""
        value = {**plain(row["candidate_json"]), "id": row["id"], "revision": row["revision"]}
        if decision:
            value |= {**plain(decision["changes_json"]), "state": decision["state"], "decision": {
                "state": decision["state"], "note": decision["feedback"], "actor": decision["decided_by"],
                "created": decision["updated_at"]}}
        else:
            value["state"] = "open"
        value |= {"project_id": row["project_id"], "origin_scope": "project" if row["project_id"] else "global",
                  "agent_note": row.get("agent_note", ""), "targets": plain(row.get("work_targets_json", [])),
                  "outcome": plain(row.get("work_outcome_json", {})), "filing": plain(row.get("filing_json", {}))}
        if row.get("work_state"):
            value["state"] = row["work_state"]
        return value

    def legacy_pending(self, ctx, args, options, uow):
        def effective(key):
            return f"COALESCE(json_extract(d.changes_json,'$.{key}'),json_extract(c.candidate_json,'$.{key}'))"

        # Never null, so that the keyset reaches every row; the ``created`` shown stays what is stored.
        order, limit = f"COALESCE({effective('created')},c.created_at,'')", args.get("limit", 50)
        source = ("FROM learning_candidates c LEFT JOIN learning_decisions d ON d.project_id IS c.project_id AND d.candidate_id=c.id "
                  f"WHERE c.project_id IS ? AND {effective('bucket')}='delta'")
        binding, after = page_position(args, ctx.project_id, "learnings_legacy_pending.v2")
        fields = ("scope", "tag", "text", "created", "reconciled_into")
        found = uow.connection.execute(
            f"SELECT c.id AS learning_id,{','.join(f'{effective(key)} AS {key}' for key in fields)},{order} AS order_key,c.work_state,"
            f"c.filing_json,d.state AS decision {source}{'' if after is None else f' AND ({order},c.id) < (?,?)'} "
            f"ORDER BY {order} DESC,c.id DESC LIMIT ?", (ctx.project_id, *(after or ()), limit + 1)).fetchall()
        items = []
        for row in found[:limit]:
            text, filing = str(row["text"] or ""), json.loads(row["filing_json"] or "{}")
            items.append({
                "learning_id": row["learning_id"], **{key: row[key] for key in fields}, "work_state": row["work_state"], "text": text[:500],
                "reconciled_into": row["reconciled_into"] or None, "text_truncated": len(text) > 500, "decision": row["decision"],
                "state": row["work_state"] or row["decision"] or "open", "filed": isinstance(filing, dict) and bool(filing)})
        cursor = None
        if len(found) > limit:
            last = found[limit - 1]
            cursor = base64.urlsafe_b64encode(canonical_bytes(
                {"binding": binding, "after": [last["order_key"], last["learning_id"]]})).decode()
        total, = uow.connection.execute(f"SELECT COUNT(*) {source}", (ctx.project_id,)).fetchone()
        return {"schema_version": 1, "items": items, "next_cursor": cursor, "count": total, "read_only": True,
                "statement": "These are historical procedural records, never a queue of accepted work awaiting execution. "
                             "They stay readable with their original IDs, notes and statuses; this target writes none and "
                             "proposes no automatic migration, conversion, import or deletion, and grants no decision, "
                             "edit, reopen or retry control over them."}

    def list(self, ctx, args, options, uow):
        decisions = {row["candidate_id"]: row for row in rows(uow, "learning_decisions", ctx.project_id)}
        pending = {identity: {"state": state} for identity, state in uow.connection.execute(
            "SELECT c.resource_id, r.state FROM resource_claims c JOIN apply_receipts r ON r.id=c.apply_id WHERE c.target_namespace=? "
            f"AND c.resource_type='learning_candidates' AND r.operation_name IN {INTAKES}", (namespace(ctx),))}
        values, failed = [], None
        for row in rows(uow, "learning_candidates", ctx.project_id):
            value = self.item(row, decisions.get(row["id"]))
            if value["filing"] or value.get("reconciled_into"):
                continue
            if row["id"] in pending:
                value["intake_pending"] = pending[row["id"]]
            elif value["state"] == "open" and value.get("bucket") == "context":
                failed = self.failed_intakes(ctx, uow) if failed is None else failed
                failure = failed.get(row["id"])
                if failure and failure["at"] >= row["updated_at"]:
                    value["intake_failed"] = failure
            values.append(value)
        if "bucket" not in args:
            values = [value for value in values if value.get("bucket") == "context"]
        counts = {state: sum(value["state"] == state for value in values) for state in STATES}
        if "state" not in args:
            values = [value for value in values if value["state"] != "implemented"]
        values = [value for value in values if all(value.get(name) == args[name] for name in ("state", *FILTERS) if name in args)]
        items, cursor = page(values, {**args, "_factual": "context-only-v2"}, ctx.project_id, "learnings_list",
                             key=lambda value: (value.get("created", ""), value["id"]))
        return {"items": items, "counts": counts, "next_cursor": cursor}

    @staticmethod
    def failed_intakes(ctx, uow):
        """learning id -> state and time of its newest accept that was not applied."""
        # The cheap conditions are in SQL: a receipt's plan can be large.
        return {change["resource"]["resource_id"]: {"state": state, "at": at} for state, at, plan in uow.connection.execute(
            "SELECT state, updated_at, change_set FROM apply_receipts WHERE target_namespace=? AND operation_name IN "
            "('learnings_review','learnings_decide') AND state IN ('failed','conflicted') ORDER BY updated_at", (namespace(ctx),))
            for change in json.loads(plan)["changes"]
            if change["resource"]["resource_type"] == "learning_decisions" and change["values"].get("state") == "accepted"}

    def get(self, ctx, args, options, uow):
        row, decision = self.stored(uow, ctx, args["learning_id"])
        item = self.item(row, decision)
        evidence, waiting = [], [item]
        for _ in range(101):  # the learning and at most 100 earlier ones
            if not waiting:
                break
            source = waiting.pop()
            evidence += [source.get("evidence", {}), *source.get("evidence_more", [])]
            waiting += [relation.get("earlier", {}) for relation in source.get("reconciliations", [])]
        sessions, cores = {entry.get("session") for entry in evidence}, {}
        for run in sorted({entry.get("run") or item.get("run") for entry in evidence} - {None, ""})[:50]:
            if stored := uow.repository("learning_runs", project_id=ctx.project_id).get(run):
                cores |= {key: core for key, core in stored["result_json"].get("cores", {}).items() if key in sessions}
        return {"item": item, "cores": cores, **reasoning_projection(uow, ctx.project_id, item)}

    def prepare_keep_both(self, ctx, args, options, uow):
        row, decision = self.stored(uow, ctx, args["learning_id"])
        require_revision(row, options.expected_revision)
        legacy.require_context(self.item(row, decision))
        value, builder = plain(row["candidate_json"]), plan_builder(
            ctx, "learnings_keep_both", args, "Keep related learning candidates separately")
        collapsed = [relation for relation in value.get("reconciliations", [])
                     if relation.get("automatic") and not relation.get("kept_both")]
        for relation in collapsed:
            old = relation["earlier"]
            existing, judged = self.stored(uow, ctx, old["id"], required=False)
            before, reopened = existing["candidate_json"] if existing else {}, None
            if existing:
                legacy.require_context(self.item(existing, judged))
                restored = plain(before)
                if relation.get("supersession"):
                    if (restored.get("superseded_by") != row["id"] or not judged or judged["state"] != "rejected"
                            or judged["revision"] != 1):
                        raise _conflict("Superseded learning has since been reviewed")
                    del restored["superseded_by"]
                    reopened = {"state": "open", "feedback": None, "decided_by": ctx.principal_id}
                    builder.record("learning_decisions", old["id"], judged, reopened)
                elif restored.get("reconciled_into") != row["id"]:
                    raise _conflict("Earlier learning reconciliation has changed")
                restored.pop("reconciled_into", None)
            else:
                restored = {key: held for key, held in old.items() if key not in ("reviewed", "revision", "state")}
                legacy.require_context(restored)
                run = uow.repository("learning_runs", project_id=ctx.project_id).get(old["run"], required=True)
                core = run["result_json"]["cores"][old["evidence"]["session"]]
                validate_item(restored, core.get("markdown"), source_core=core)
            restored["reconciliation_reviewed"] = True
            builder.record("learning_candidates", old["id"], existing,
                           {**({} if existing else {"id": old["id"]}), "candidate_json": restored})
            after = restored
            if reopened:
                before = self.item(existing, judged)
                after = self.item({**existing, "candidate_json": restored}, {**judged, **reopened, "updated_at": builder.at})
            record_history(builder, old["id"], before, after)
            relation["kept_both"] = True
        if not collapsed:
            raise DomainError("invalid_transition", "No collapsed learning remains to restore")
        builder.record("learning_candidates", row["id"], row, {"candidate_json": value})
        record_history(builder, row["id"], row["candidate_json"], value)
        return builder.build()

    def prepare_extract(self, ctx, args, options, uow):
        require_global(ctx.project_id)
        if args.get("supersession_mode") == "apply" and ctx.principal_kind != "human":
            raise DomainError("forbidden", "Only the owner may enable automatic supersession for an extraction")
        if args.get("agent_id"):
            profile = uow.repository("agent_profiles", project_id=None).get(args["agent_id"])
            if not profile or profile["profile_json"].get("role", {}).get("id") == "learning-applier":
                raise DomainError("forbidden", "Selected transcript agent is outside this learning workspace or excluded")
        builder = plan_builder(ctx, "learnings_extract", args, "Extract learning candidates")
        prepare_job(builder, uow, "learnings.extract", args, programs=self.programs)
        return builder.build()

    def prepare_decision(self, name, ctx, args, options, uow):
        """The plan of learnings_review, learnings_edit or learnings_decide, which records the owner's instruction for them.
        Accepting a factual learning also files it into Context."""
        delegated = name == "learnings_decide"
        if delegated and (ctx.principal_kind != "agent" or not ctx.role_artifact_ref or ctx.role_artifact_ref.id != "learning-applier"):
            raise DomainError("forbidden", "Only Learning Applier can record an instructed learning decision")
        row, previous = self.stored(uow, ctx, args["learning_id"])
        candidate = plain(row["candidate_json"])
        if candidate.get("reconciled_into"):
            raise DomainError("invalid_transition", "This learning was combined with its answer; use Keep both separately before "
                                                    "reviewing it")
        current = legacy.require_context(self.item(row, previous))
        if delegated:
            require_revision(row, options.expected_revision)
            if current["state"] != "open" or current["filing"]:
                raise DomainError("invalid_transition", "Instructed decisions require an open, unfiled learning")
        given = [args[key] or None for key in ("reasoning", "feedback") if key in args]
        if len(set(given)) > 1:
            raise _invalid("feedback is the legacy name of reasoning; give one of them, or make them equal")
        state, feedback = (previous["state"], previous["feedback"]) if previous else ("open", None)
        if current["filing"]:
            if name == "learnings_review" and args["state"] == "accepted" and (not given or given[0] == feedback):
                return plan_builder(ctx, name, args, "Context intake already committed").build()
            raise _invalid("This learning has been handed to Context; make further corrections there")
        if claim := _claim(ctx, uow, row["id"]):
            raise DomainError("busy", "This learning has an unfinished context intake; resume the existing intake", retryable=True,
                              details={"intake_receipt_id": claim["apply_id"]})
        require_revision(row, options.expected_revision)
        changes = plain(previous["changes_json"]) if previous else {}
        if name == "learnings_edit":
            if row.get("work_state"):
                raise _invalid("Learning content cannot change during or after work")
            try:
                validate_edit(current, args["changes"])
            except LearnError as exc:
                raise _invalid(str(exc)) from exc
            legacy.require_context({**current, **plain(args["changes"])})
            changes.update(args["changes"])
            candidate["edits"] = [*candidate.get("edits", []), {"set": args["changes"], "actor": ctx.principal_id}]
        else:
            was, state = state, args["state"]
            if state == "open" and candidate.get("superseded_by"):
                del candidate["superseded_by"]
                candidate["reconciliation_reviewed"], feedback = True, None
            if given:
                feedback = given[0]
            if state != was:
                if row.get("work_state") or state == "open" and current["state"] not in ("accepted", "rejected"):
                    raise _invalid("Invalid owner review transition")
                if state != "open" and current["state"] != "open":
                    raise _invalid("Revert the decision before reviewing it again")
            elif not given and not (state == "accepted" and current["bucket"] == "context"):
                raise _invalid("Learning already has this decision")
        builder = plan_builder(ctx, name, args, "Edit learning" if name == "learnings_edit" else "Review learning")
        updates = {"candidate_json": candidate, "updated_at": builder.at}
        values = {"state": state, "feedback": feedback, "changes_json": changes, "decided_by": ctx.principal_id,
                  **({} if previous else {"candidate_id": row["id"]})}
        after = self.item({**row, **updates, "revision": row["revision"] + 1}, {**(previous or {}), **values, "updated_at": builder.at})
        if state == "accepted" and after["bucket"] == "context":
            after["filing"] = updates["filing_json"] = self._file(ctx, builder, after, uow, delegated)
        builder.record("learning_candidates", row["id"], row, updates)
        builder.record("learning_decisions", row["id"], previous, values)
        said = after["decision"]
        if delegated:
            said |= {"owner_instruction": args["owner_instruction"], "instruction_source": "agent_reported_owner_conversation"}
            if args.get("agent_rationale"):
                said["agent_rationale"] = args["agent_rationale"]
        if given:
            said["reasoning_source"] = "owner_conversation_via_agent" if delegated else "owner_direct"
        record_history(builder, row["id"], current, after)
        return builder.build()

    def _file(self, ctx, builder, item, uow, delegated):
        """Adds the Context intake of an accepted learning to its plan and returns what the learning records of it."""
        if self.documents is None:
            raise DomainError("operation_unavailable", "Context intake is not installed")
        body, digest = intake_snapshot(item)
        upload, upload_id, job_id = self.documents.prepare_learning_intake(
            ctx, {"body": body, "title": f"{item['tag'].title()}: {item['text'][:120]}", "source": "accepted-learning"}, uow,
            metadata={"format": "learning-v1", "learning_tag": item["tag"], "source_snapshot_hash": digest},
            source_refs=[{"resource_type": "learning_candidates", "resource_id": item["id"], "project_id": ctx.project_id}])
        append_plan(builder, upload, "context_upload")
        if delegated or ctx.project_id is None:
            # Here the filing is part of accepting this frozen text, and needs no grant to upload any other. Renamed in the
            # builder: a renamed copy of ``upload`` would hash its whole content again, inside the write transaction.
            builder.changes = [replace(change, operation_name=builder.operation) if change.operation_name == "context_upload"
                               else change for change in builder.changes]
        return {"upload_id": upload_id, "job_id": job_id, "snapshot_hash": digest}

    def intake_status(self, ctx, args, options, uow):
        row, _ = self.stored(uow, ctx, args["learning_id"])
        claim = _claim(ctx, uow, row["id"])
        receipt = uow.repository("apply_receipts").get(claim["apply_id"]) if claim else None
        if receipt and receipt["operation_name"] not in INTAKES:
            raise DomainError("busy", "Learning has a different unfinished operation")
        return {"learning_id": row["id"], "filing": row["filing_json"], "pending": {
            "receipt_id": receipt["id"], "state": receipt["state"], "error": receipt["error_json"]} if receipt else None}

    def resume_intake(self, ctx, learning_id):
        """Replays the unfinished accept from its own receipt; call it outside any transaction."""
        status = self.app.invoke_or_raise(ctx, "learnings_intake_status", {"learning_id": learning_id}).data
        if status["filing"]:
            return {"filing": status["filing"], "pending": None}
        if not status["pending"]:
            raise DomainError("not_found", "No unfinished intake; review the learning to accept it")
        if self.app.file_executor is None:
            raise DomainError("operation_unavailable", "Durable file execution is not installed")
        return self.app.file_executor.resume(self.app, status["pending"]["receipt_id"])

    def prepare_batch(self, ctx, args, options, uow):
        require_global(ctx.project_id)  # A job prepared before learning became Global-only ends here too.
        builder = plan_builder(ctx, "learnings_record_batch", args, "Record verified learning extraction")
        run, items, evidence = args["run"], args["items"], args.get("evidence", [])

        def lookup(identity):
            if fresh := next((item for item in items if identity is not None and item.get("id") == identity), None):
                return fresh
            row, decision = self.stored(uow, ctx, identity, required=False) if identity is not None else (None, None)
            return {**plain(row["candidate_json"]), **(plain(decision["changes_json"]) if decision else {})} if row else None

        legacy.guard_batch(items, evidence, lookup)
        for item in items:
            core = run.get("cores", {}).get((item.get("evidence") or {}).get("session"))
            if not isinstance(core, dict):
                raise _invalid("Learning output requires its source core")
            try:
                validate_item(item, core.get("markdown"), source_core=core)
            except ValueError as exc:
                raise _invalid(str(exc)) from exc
            if self.stored(uow, ctx, item["id"], required=False)[0]:
                raise _conflict("Learning candidate already exists")
            builder.record("learning_candidates", item["id"], None, {"id": item["id"], "candidate_json": item})
        earlier = {}  # id -> (stored row, its candidate with every line applied)
        for line in evidence:
            identity, kind = line["of"], line.get("kind")
            if identity not in earlier:
                row, _ = self.stored(uow, ctx, identity)
                earlier[identity] = row, plain(row["candidate_json"])
            row, value = earlier[identity]
            if kind == "related":
                require_revision(row, line.get("revision"), argument="revision")
                value["reconciliations"] = [*value.get("reconciliations", []), *line["reconciliations"]]
            elif kind in ("reconciled", "superseded"):
                self._replace(ctx, builder, args, line, row, value, uow)
            else:
                value["evidence_more"] = [*value.get("evidence_more", []), line["evidence"], *line.get("evidence_more", [])]
        for identity, (row, value) in earlier.items():
            builder.record("learning_candidates", identity, row, {"candidate_json": value})
        for record in args.get("processed", []):
            session = record["session_id"]
            prior = uow.repository("learning_scan_state", project_id=ctx.project_id).get(session)
            revision = prior["revision"] if prior else 0
            if record.get("expected_scan_revision", revision) != revision:
                raise _conflict("Transcript scan changed during extraction; late results were not published")
            builder.record("learning_scan_state", session, prior, {
                "transcript_hash": record["transcript_hash"], "state_json": {**record, "run_id": run["id"]},
                **({} if prior else {"session_id": session})})
        builder.record("learning_runs", run["id"], None, {"id": run["id"], "result_json": run})
        return builder.build()

    def _replace(self, ctx, builder, args, line, row, value, uow):
        """Marks the untouched earlier learning ``value`` as reconciled into, or superseded by, the one ``line`` names."""
        identity, into, run = row["id"], line["into"], args["run"]
        _, decision = self.stored(uow, ctx, identity)
        if row["revision"] != line.get("revision") or value.get("reconciled_into") or _touched(ctx, uow, row, decision):
            raise _conflict("Earlier learning was reviewed or changed during reconciliation")
        survivor = next((item for item in args["items"] if item["id"] == into), None)
        related = [entry for entry in args["evidence"] if entry.get("kind") == "related" and entry["of"] == into]
        relations = survivor.get("reconciliations", []) if survivor else [
            relation for entry in related for relation in entry["reconciliations"]]
        relation = next((relation for relation in relations if relation.get("automatic") and relation["earlier"]["id"] == identity), None)
        if relation is None:
            raise _invalid("Reconciliation requires its surviving candidate and evidence")
        if line["kind"] == "reconciled":
            value["reconciled_into"] = into
            record_history(builder, identity, row["candidate_json"], value)
            return
        if survivor is None:
            stored, judged = self.stored(uow, ctx, into)
            require_revision(stored, related[0].get("revision"), argument="revision")
            if _touched(ctx, uow, stored, judged):
                raise _conflict("Replacement learning was reviewed during reconciliation")
            survivor = plain(stored["candidate_json"])
        if (run.get("supersession_mode") != "apply" or not survivor or not relation.get("supersession")
                or value.get("reconciliation_reviewed") or relation["earlier"].get("evidence") != value.get("evidence")
                or not supersession_supported(value, survivor, relation.get("assessment", {}), relation["kind"])):
            raise _invalid("Supersession requires a newer fully supported replacement")
        value |= {"superseded_by": into, "supersession": {
            "reason": relation["reason"], "kind": relation["kind"], "run": run["id"], "replacement_id": into,
            "assessment": relation["assessment"]}}
        rejection = {"candidate_id": identity, "state": "rejected", "feedback": f"Superseded by {into}: {relation['reason']}",
                     "changes_json": {}, "decided_by": ctx.principal_id}
        builder.record("learning_decisions", identity, None, rejection)
        record_history(builder, identity, self.item(row),
                       self.item({**row, "candidate_json": value}, {**rejection, "updated_at": builder.at}))

    def apply(self, ctx, plan, uow):
        changed = apply_records(ctx, plan, uow)
        if self.documents:
            self.documents.library.refresh_managed({
                change.resource.resource_id for change in plan.changes
                if change.resource.resource_type == "documents" and change.action != "policy_effect"}, uow)
        if plan.operation_name == "learnings_extract":
            return {"job_id": changed[0]["id"], "state": changed[0]["state"]}
        if plan.operation_name == "learnings_record_batch":
            return {"run_id": plan.arguments["run"]["id"], "items": len(plan.arguments["items"])}
        return {"item": self.item(*self.stored(uow, ctx, plan.arguments["learning_id"]))}

    def register(self):
        lookup = learning_lookup()
        by_id, dashboard = schema({"learning_id": IDENTITY}, ("learning_id",)), {"owner_only": True, "supports_signoff": False}
        reads = {"effect_kind": "read", "supports_signoff": False}
        reviews = {**located(lookup), "apply": self.apply, "validate_targets": self.validated, "supports_signoff": False}
        batch = {"type": "array", "maxItems": 2000, "items": {"type": "object", "maxProperties": 40}}

        def add(name, arguments, **fields):
            self.app.registry.register(OperationDescriptor(name, arguments, **SCOPE, **fields))

        def decide(name):
            return lambda ctx, args, options, uow: self.prepare_decision(name, ctx, args, options, uow)

        self.register_review(lookup)
        add("learnings_decide", schema({
            "learning_id": IDENTITY, "state": {"enum": ["accepted", "rejected"]},
            "owner_instruction": _text(8000, "operations-exact-owner-instruction-from-the-current-conversation-authorizing",
                                       1, pattern=r"\S"),
            "reasoning": _text(8000, "operations-the-owner-s-own-explanation-for-this-decision"),
            "agent_rationale": _text(8000, "operations-optional-rationale-of-the-recording-agent-it-is"),
            "feedback": _text(8000, "operations-legacy-name-of-reasoning")}, ("learning_id", "state", "owner_instruction")),
            exposure={"mcp"}, prepare=decide("learnings_decide"),
            **{**reviews, **located(lookup, instruction_text("operations-learning-applier-only-record-the-owner-s-explicit"))})
        add("learnings_intake_status", by_id, **dashboard, effect_kind="read", exposure={"dashboard", "worker"},
            read=self.intake_status, **located(lookup))
        add("learnings_list", schema({**PAGE, "state": {"enum": list(STATES)}, **FILTERS}), **reads, read=self.list)
        add("learnings_get", by_id, **reads, read=self.get, **located(lookup))
        add("learnings_legacy_pending", schema(PAGE), **reads, read=self.legacy_pending,
            description=instruction_text("operations-read-only-inventory-of-retained-procedural-bucket-delta"))
        add("learnings_keep_both", by_id, **dashboard, exposure={"dashboard"}, prepare=self.prepare_keep_both,
            apply=self.apply, validate_targets=self.factual, **located(lookup))
        add("learnings_extract", EXTRACT_ARGUMENTS, prepare=self.prepare_extract, apply=self.apply, validate_targets=self.factual)
        for name, properties in (
                ("learnings_review", {"state": {"enum": ["open", "accepted", "rejected"]}, "feedback": _text(8000)}),
                ("learnings_edit", {"changes": schema({**FILTERS, "text": _text(16000, minimum=1)})})):
            add(name, schema({"learning_id": IDENTITY, **properties}, ("learning_id", next(iter(properties)))), owner_only=True,
                exposure=frozenset({"dashboard", "worker"}), prepare=decide(name), **reviews)
        add("learnings_record_batch", schema({
            "items": batch, "evidence": batch,
            "processed": {"type": "array", "maxItems": 100, "items": schema({
                "session_id": IDENTITY, "transcript_hash": {"type": "string", "pattern": "^[a-f0-9]{64}$"}, "source_id": TEXT,
                "agent_id": {"anyOf": [UUID, {"type": "null"}]}, "source_kind": {"type": "string"},
                "status": {"enum": ["complete", "retry", "needs_attention"]},
                "attempts": {"type": "integer", "minimum": 1, "maximum": 3}, "last_error": TEXT,
                "expected_scan_revision": {"type": "integer", "minimum": 0}},
                ("session_id", "transcript_hash", "source_id", "agent_id"))},
            "run": {"type": "object", "required": ["id", "cores"], "properties": {"id": UUID, "cores": {"type": "object"}}}},
            ("items", "run")), exposure=frozenset({"worker"}), prepare=self.prepare_batch, apply=self.apply,
            validate_targets=self.factual)
        return self

    def factual(self, context, plan, uow):
        # The limit is read at each call, since the configured Context ports may change.
        ports = getattr(getattr(self.documents, "filing", None), "ports", None)
        validation.validate_factual_plan(context, plan, uow, source_bytes=getattr(ports, "source_bytes", None))

    @property
    def validated(self):
        return legacy.compose(self.documents.validate_targets if self.documents else None, self.factual)


def register_operations(application, programs, authority=None):
    return LearningOperations(application, programs, authority).register()
