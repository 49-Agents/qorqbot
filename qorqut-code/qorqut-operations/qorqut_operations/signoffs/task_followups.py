"""Tracks one clause of the owner's input as an open outcome on a Task, for the agent that holds the claim on the submission. Task,
outcome and disposition are written together. Neither the clause nor the Task is an approval of what the owner asked for."""

from qorqut_operations.application.plans import DATE, IDENTITY, UUID, PlanBuilder, schema
from qorqut_operations.application.registry import OperationDescriptor
from qorqut_operations.contracts import DomainError, canonical_hash, plain
from qorqut_operations.errors import require
from qorqut_operations.global_agents import is_coordinator
from qorqut_operations.records.locate import marks
from qorqut_operations.storage.specs import TableSpec
from .lookup import LOCATED
from .prefix import SIGNOFF_ID, complete_signoff_id
from .sources import COMMON, SCOPE
from .task_links import linked_task

NAME = "signoffs_submission_track"
TABLES = {"signoff_submission_tasks": TableSpec(("followup_key",), mutable=False, revision_column=None)}
SCHEMA = (
    """CREATE TABLE signoff_submission_tasks (
 followup_key TEXT PRIMARY KEY,
 submission_id TEXT NOT NULL REFERENCES signoff_submissions(id),
 clause_id TEXT NOT NULL,
 operation_kind TEXT NOT NULL CHECK(operation_kind='task'),
 definition_hash TEXT NOT NULL,
 task_id TEXT NOT NULL REFERENCES tasks(id),
 outcome_id TEXT NOT NULL REFERENCES task_outcomes(id),
 created_by TEXT NOT NULL REFERENCES principals(id),
 created_at TEXT NOT NULL,
 UNIQUE(submission_id,clause_id,operation_kind))""",
    """CREATE TRIGGER signoff_submission_tasks_no_update BEFORE UPDATE ON signoff_submission_tasks
 BEGIN SELECT RAISE(ABORT,'Submission Task bindings are immutable'); END""",
    """CREATE TRIGGER signoff_submission_tasks_no_delete BEFORE DELETE ON signoff_submission_tasks
 BEGIN SELECT RAISE(ABORT,'Submission Task bindings are immutable'); END""",
)


def _text(limit):
    return {"type": "string", "minLength": 1, "maxLength": limit}


class SubmissionTaskFollowups:
    def __init__(self, service):
        self.service = service

    def descriptor(self):
        fields = {"signoff_id": SIGNOFF_ID, "submission_id": UUID, "generation": {"type": "integer", "minimum": 1}, "clause_id": IDENTITY,
                  "title": _text(1000), "task_id": IDENTITY, "due": DATE, "evidence_key": _text(2000), "evidence_requirement": _text(2000),
                  "next_check_at": _text(64)}
        return OperationDescriptor(
            NAME, schema({**SCOPE, **fields}, [name for name in fields if name not in ("task_id", "due")]), **COMMON,
            locate_scope=self.service.lookup, complete_references=complete_signoff_id(NAME), description=(
                "Atomically track one persisted owner-input clause on a real Task with an open acceptance item. For an owner submission "
                "in your inbox, use inbox_resolve instead; this is for cases it does not cover. Retry reuses its stable binding, "
                "including settled work. Only the current addressed Ordubashy may call this. This never approves an action, dispatches "
                "a worker or calls a provider. Omit task_id to create a Task in this scope; otherwise name an existing open Task in "
                "this scope. A Global input may also name a project Task where Ordubashy is authorized, and a project input a Global "
                "Task. " + LOCATED),
            prepare=self.prepare, apply=self.apply, replay_validator=self.validate_replay)

    def context(self, ctx, args, uow):
        ctx, submission = self.service.submissions.context(ctx, args, uow)
        require(is_coordinator(uow.connection, ctx.principal_id), "Only the current addressed Ordubashy may track owner intake",
                "forbidden")
        require(submission["principal_kind"] == "human" and submission["principal_role"] in ("owner", "project_owner"),
                "A follow-up requires authenticated owner source provenance", "forbidden")
        return ctx, submission

    @staticmethod
    def binding(uow, submission_id, clause_id):
        row = uow.connection.execute("SELECT * FROM signoff_submission_tasks WHERE submission_id=? AND clause_id=? "
                                     "AND operation_kind='task'", (submission_id, clause_id)).fetchone()
        return row and dict(row)

    @staticmethod
    def definition(args):
        return canonical_hash({name: args.get(name) for name in (
            "title", "task_id", "due", "evidence_key", "evidence_requirement", "next_check_at")})

    def check(self, ctx, args, uow):
        """``(context, submission, clause, its binding or None)``. A repeat after the handling is fine for whoever handled it."""
        ctx, submission = self.context(ctx, args, uow)
        submissions, state, generation = self.service.submissions, submission["processing"], args["generation"]
        existing = self.binding(uow, submission["id"], args["clause_id"])
        repeated = existing and (state["status"], state["generation"], state["claimed_by"]) == ("handled", generation, ctx.principal_id)
        require(repeated or submissions.claimed(ctx, submission, generation, self.service.clock()),
                "Claim expired or was superseded; stale handlers cannot create work", "stale_submission_claim")
        require(state["clauses"] is not None, "Persist the complete clause set before creating follow-ups", "submission_unresolved")
        clause = next((clause for clause in state["clauses"] if clause["id"] == args["clause_id"]), None)
        require(clause and clause["kind"] in ("request", "question"), "Track one actionable clause of this exact submission")
        require(not existing or existing["definition_hash"] == self.definition(args),
                "The stable clause already has a different Task follow-up definition", "idempotency_conflict")
        return ctx, submission, clause, existing

    def prepare(self, ctx, args, options, uow):
        return PlanBuilder(self.check(ctx, args, uow)[0], NAME, args, "Track owner follow-up").build()

    def validate_replay(self, ctx, args, result, uow):
        self.context(ctx, args, uow)
        if link := self.binding(uow, args["submission_id"], args["clause_id"]):
            linked_task(self.service.app, ctx, link["task_id"], uow, submission_id=args["submission_id"]).read(uow)

    def local_effect(self, ctx, name, args, uow):
        require(name in ("tasks_create", "tasks_outcome_add", "tasks_outcome_report"), "Intake may only create local Task records",
                "forbidden")
        return self.service.app._compose(
            ctx, name, args, uow, only_records="Intake cannot execute non-record effects",
            needs_approval="Task policy requires approval; owner intake is not execution authority")

    @staticmethod
    def source(submission, clause):
        return f"signoff-submission:{submission['id']}#clause:{clause['id']}"

    def task(self, ctx, source, clause, uow, *, task_id=None, fields=None):
        """``(link, Task as tasks_get shows it)`` of the open Task ``task_id``, or of a new one with ``fields``."""
        if task_id:
            answer = source.partition("#")[0].partition(":")[2]  # of ``source()``; other inputs have no card links
            target = linked_task(self.service.app, ctx, task_id, uow, submission_id=answer)
            task = target.read(uow)
            # A pending Signoff hides the stored state behind ``needs_input``.
            require(task.get("work_status", task["status"]) not in ("done", "cancelled") and not task.get("archived"),
                    "New intake cannot silently reopen settled work", "invalid_transition")
            return target, task
        overview = (f"Owner input: {source}\n\nRecorded interpretation: {clause['text']}\n\n"
                    "This source records the request, not execution approval. Check the full input before acting.")
        if fields.get("overview"):
            overview = f"{fields['overview']}\n\n{overview}"
        task = self.local_effect(ctx, "tasks_create", {"scope": "project" if ctx.project_id else "global", **fields, "overview": overview},
                                 uow)["task"]
        return linked_task(self.service.app, ctx, task["id"], uow), task

    def outcome(self, target, source, fields, uow, *, blocker=None):
        named = {"scope": target.scope, "task_id": target.task_id}
        try:
            self.local_effect(target.ctx, "tasks_outcome_add", {**named, **fields, "source_ref": source}, uow)
            outcome = uow.connection.execute("SELECT id,revision FROM task_outcomes WHERE task_id=? AND outcome_key=?",
                                             (target.task_id, fields["outcome_key"])).fetchone()
            require(outcome, "Task adapter did not persist the required outcome", "invalid_result")
            if blocker:
                self.local_effect(target.ctx, "tasks_outcome_report", {
                    **named, "outcome_id": outcome["id"], "expected_outcome_revision": outcome["revision"],
                    "evidence_key": fields["evidence_key"], "reference": source, "label": "unverified", "blocker": blocker,
                    **{name: fields[name] for name in ("next_actor_id", "next_check_at")}}, uow)
        except DomainError as error:
            raise target.refusal(error) from error
        return dict(outcome)

    def bind(self, ctx, submission, clause, task_id, outcome_id, definition, uow):
        values = (clause["followup_key"] + ":task", submission["id"], clause["id"], "task", definition, task_id, outcome_id,
                  ctx.principal_id, self.service.clock())
        uow.connection.execute(f"INSERT INTO signoff_submission_tasks VALUES{marks(values)}", values)
        self.service.submissions.record_disposition(submission["id"], self._tracked(clause, task_id), uow)

    @staticmethod
    def _tracked(clause, task_id):
        return {"clause_id": clause["id"], "kind": "tracked", "ref": {"type": "task", "id": task_id}}

    def apply(self, ctx, plan, uow):
        uow.require_write()
        args = plain(plan.arguments)
        ctx, submission, clause, existing = self.check(ctx, args, uow)
        if existing:
            target = linked_task(self.service.app, ctx, existing["task_id"], uow, submission_id=submission["id"])
        else:
            source, due = self.source(submission, clause), {"due": args["due"]} if args.get("due") else {}
            target, task = self.task(ctx, source, clause, uow, task_id=args.get("task_id"), fields={"title": args["title"], **due})
            outcome = self.outcome(target, source, {
                "outcome_key": clause["id"], "description": args["title"],
                **{name: args[name] for name in ("evidence_key", "evidence_requirement")},
                "next_actor_id": ctx.principal_id, "next_check_at": args["next_check_at"], **due}, uow)
            self.bind(ctx, submission, clause, task["id"], outcome["id"], self.definition(args), uow)
            existing = self.binding(uow, submission["id"], clause["id"])
        return {"followup": existing, "task": target.read(uow),
                "submission": self.service.submissions.view({"id": submission["signoff_id"]}, uow, submission["id"])}

    @staticmethod
    def validate_disposition(submission_id, clause, disposition, uow):
        """A clause that is tracked has the disposition of its binding, and no other clause is ``tracked``."""
        link = SubmissionTaskFollowups.binding(uow, submission_id, clause["id"])
        if link:
            # Where the clause's lasting rule went says nothing about the work.
            said = {key: value for key, value in disposition.items() if key != "rule"}
            problem = said != SubmissionTaskFollowups._tracked(clause, link["task_id"]) and (
                "kind/ref: use tracked and the Task from signoffs_submission_track "
                "(ref.type=task, ref.id=followup.task_id); omit reply_id and reason")
        else:
            problem = disposition["kind"] == "tracked" and (
                "kind: an informational clause cannot be tracked; use no_action with a reason if no work is needed"
                if clause["kind"] == "informational" else "kind=tracked needs a bound Task ref: run "
                "signoffs_submission_track first, then use ref.type=task and ref.id=followup.task_id")
        require(not problem, problem, "submission_unresolved")
