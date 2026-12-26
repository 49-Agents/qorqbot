"""What the owner submitted on a Signoff, kept unchanged as evidence and never as authority, and how far the agent that received it
has handled it: it claims the submission for a time, splits it into clauses and accounts for each of them."""

from collections import defaultdict
from datetime import datetime, timedelta
import json

from qorqut_operations.application.plans import UUID, PlanBuilder, schema
from qorqut_operations.application.registry import OperationDescriptor
from qorqut_operations.contracts import DomainError, canonical_hash, new_id, plain, utc_text
from qorqut_operations.discussion.threads import read_attribution
from qorqut_operations.errors import require
from qorqut_operations.project_lifecycle import is_installation_owner, owner_may_act
from qorqut_operations.records.locate import marks
from qorqut_operations.storage.specs import TableSpec
from .dependencies import REOPENED
from .lookup import LOCATED
from .prefix import SIGNOFF_ID, complete_signoff_id
from .sources import COMMON, SCOPE
from .task_links import linked_task

TABLES = {"signoff_submissions": TableSpec(("id",), mutable=False, revision_column=None),
          "signoff_submission_state": TableSpec(("submission_id",), revision_column=None)}
CLAUSE_KINDS = ("request", "question", "informational")
CLAUSE_TEXT_LIMIT = 8000
CLAUSE_LIMIT = 100
SCHEMA = (
    """CREATE TABLE signoff_submissions (
    id TEXT PRIMARY KEY, signoff_id TEXT NOT NULL REFERENCES signoffs(id),
    submission_version INTEGER NOT NULL CHECK(submission_version>0),
    principal_id TEXT NOT NULL REFERENCES principals(id),
    principal_kind TEXT NOT NULL CHECK(principal_kind='human'),
    principal_role TEXT NOT NULL CHECK(principal_role IN ('owner','project_owner')),
    channel TEXT NOT NULL, request_id TEXT NOT NULL, created_at TEXT NOT NULL,
    input_kind TEXT NOT NULL CHECK(input_kind IN ('response','decision','comment')),
    proposal_revision INTEGER NOT NULL, status_revision INTEGER NOT NULL,
    payload_hash TEXT NOT NULL, draft_revision INTEGER,
    payload_json TEXT NOT NULL CHECK(json_valid(payload_json)),
    proposal_json TEXT NOT NULL CHECK(json_valid(proposal_json)),
    decision_json TEXT NOT NULL CHECK(json_valid(decision_json)),
    UNIQUE(signoff_id,submission_version))""",
    """CREATE TRIGGER signoff_submissions_no_update BEFORE UPDATE ON signoff_submissions
    BEGIN SELECT RAISE(ABORT,'Signoff submissions are immutable'); END""",
    """CREATE TRIGGER signoff_submissions_no_delete BEFORE DELETE ON signoff_submissions
    BEGIN SELECT RAISE(ABORT,'Signoff submissions are immutable'); END""",
    """CREATE TABLE signoff_submission_state (
    submission_id TEXT PRIMARY KEY REFERENCES signoff_submissions(id),
    event_id INTEGER UNIQUE REFERENCES inbox_events(id), published_at TEXT,
    status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','processing','blocked','handled')),
    generation INTEGER NOT NULL DEFAULT 0 CHECK(generation>=0),
    claimed_by TEXT REFERENCES principals(id), lease_until TEXT, handler_version TEXT,
    clauses_json TEXT CHECK(clauses_json IS NULL OR json_valid(clauses_json)),
    dispositions_json TEXT CHECK(dispositions_json IS NULL OR json_valid(dispositions_json)),
    last_attempt_at TEXT, handled_at TEXT, blocker TEXT)""",
    "CREATE INDEX signoff_submission_pending ON signoff_submission_state(event_id,status)",
)
_FAULTS = ("submission_unresolved", "validation_error", "not_found")


def _words(limit, description=None):
    return {"type": "string", "minLength": 1, "maxLength": limit, **({"description": description} if description else {})}


def _set(uow, identity, **values):
    uow.connection.execute(f"UPDATE signoff_submission_state SET {','.join(name + '=?' for name in values)} WHERE submission_id=?",
                           (*values.values(), identity))


def _clause_key(clause):
    return clause["kind"], clause["text"]


class Submissions:
    def __init__(self, service):
        self.service = service

    @staticmethod
    def owner_role(ctx, row, uow):
        if ctx.principal_kind != "human":
            return None
        if is_installation_owner(uow.connection, ctx.principal_id):
            return "owner"
        return "project_owner" if owner_may_act(uow.connection, ctx.principal_id, row["review_project_id"]) else None

    @staticmethod
    def input_key(payload):
        """Equal for the same input whatever the order of its choices and answers."""
        def ordered(value):
            chosen = value.get("selected_choices")
            return {**value, "selected_choices": sorted(chosen)} if isinstance(chosen, list) else {**value}

        value = ordered(payload)
        if isinstance(value.get("answers"), list):
            value["answers"] = sorted((ordered({"selected_choices": [], **answer}) for answer in value["answers"]),
                                      key=lambda answer: answer["question_id"])
        return canonical_hash(value)

    def capture(self, ctx, row, payload, decision, uow, *, kind="response"):
        """Keeps one input of the owner on the Signoff ``row`` and returns the decision with its id. An input that says something ends
        the wait of the linked Tasks; an empty acknowledgement is handled at once."""
        role = self.owner_role(ctx, row, uow)
        require(role, "Canonical owner input requires the authenticated owner", "forbidden")
        identity, clock = new_id(), self.service.clock
        proposal = {name: row.get(name) for name in (
            "review_project_id", "proposer_agent_id", "proposer_principal_id", "operation_name", "proposal_revision", "status_revision",
            "payload_hash", "preview_json", "request_key", "affected_scope_json", "supersedes_id")}
        decision = {**decision, "submission_id": identity}
        version = uow.connection.execute("SELECT COALESCE(max(submission_version),0)+1 FROM signoff_submissions WHERE signoff_id=?",
                                         (row["id"],)).fetchone()[0]
        values = (identity, row["id"], version, ctx.principal_id, "human", role, ctx.source, ctx.request_id, clock(), kind,
                  row["proposal_revision"], row["status_revision"], row["payload_hash"], decision.get("draft_revision"),
                  *map(json.dumps, (payload, proposal, decision)))
        uow.connection.execute(f"INSERT INTO signoff_submissions VALUES{marks(values)}", values)
        uow.connection.execute("INSERT INTO signoff_submission_state(submission_id) VALUES(?)", (identity,))
        if self.blank({"input_kind": kind, "payload": payload, "proposal": proposal}):
            _set(uow, identity, status="handled", clauses_json="[]", dispositions_json="[]", handled_at=clock(),
                 handler_version="blank-ack-v1")
        else:
            self.service.task_wakes.wake(ctx, row, uow)
        return decision

    @staticmethod
    def view(row, uow, submission_id=None):
        record = uow.connection.execute(
            "SELECT * FROM signoff_submissions WHERE signoff_id=? AND id=coalesce(?,id) ORDER BY submission_version DESC LIMIT 1",
            (row["id"], submission_id or None)).fetchone()
        require(record or not submission_id, "Submission is unavailable on this Signoff", "not_found")
        if record is None:
            return None
        state = uow.connection.execute("SELECT * FROM signoff_submission_state WHERE submission_id=?", (record["id"],)).fetchone()

        def decoded(stored, names):
            columns = [f"{name}_json" for name in names]
            return ({name: stored[name] for name in stored.keys() if name not in columns}
                    | {name: json.loads(stored[column] or "null") for name, column in zip(names, columns)})

        return {"schema_version": 1, **decoded(record, ("payload", "proposal", "decision")),
                "processing": decoded(state, ("clauses", "dispositions"))}

    def descriptors(self):
        generation = {"generation": {"type": "integer", "minimum": 1}}
        clause = schema({"kind": {"enum": [*CLAUSE_KINDS]}, "text": _words(CLAUSE_TEXT_LIMIT)}, ("kind", "text"))
        ref = schema({"type": {"enum": [*self.service.ports.references.targets]}, "id": _words(200)}, ("type", "id"))
        disposition = schema({
            "clause_id": _words(200, "Use each persisted ID from signoffs_submission_resolve exactly once."),
            "kind": {"enum": ["tracked", "answered", "waiting", "no_action"],
                     "description": "For tracked, run signoffs_submission_track first. Use only clause_id, kind and ref."},
            "ref": {**ref, "description": "tracked: type=task, id=followup.task_id. waiting: another pending, unsuperseded Signoff. "
                    "answered: Task or Signoff containing the answer. no_action: omit."},
            "reply_id": _words(200, "Required for answered: exact agent-authored, owner-visible reply at or after submission. "
                               "Use the Task comment ID, a note ID on the referenced Signoff, or a different to-read card ID "
                               "as both ref.id and reply_id."),
            "reason": _words(2000, "Required for no_action, only for an informational clause. Explain why no work is needed.")},
            ("clause_id", "kind"))
        elsewhere = " For an owner submission in your inbox, use inbox_resolve instead; these operations are for cases it does not cover."

        def step(name, properties, required, description, scope=elsewhere, **more):
            name = "signoffs_submission_" + name
            return OperationDescriptor(
                name, schema({**SCOPE, "signoff_id": SIGNOFF_ID, "submission_id": UUID, **properties},
                             ("signoff_id", "submission_id", *required)), **COMMON, locate_scope=self.service.lookup,
                complete_references=complete_signoff_id(name), **more,
                description=f"{description}{scope} Intake never grants execution authority. {LOCATED}",
                prepare=lambda ctx, args, options, uow: self.prepare(name, ctx, args, uow), apply=self.apply,
                replay_validator=self.validate_replay)

        return (
            step("claim", {"handler_version": _words(200), "lease_seconds": {"type": "integer", "minimum": 1, "maximum": 900}},
                 ("handler_version",), "Lease a pending or blocked submission or take over an expired claim. "
                 "Use the returned generation for subsequent calls."),
            step("resolve", {**generation, "clauses": {"type": "array", "maxItems": CLAUSE_LIMIT, "items": clause}},
                 ("generation", "clauses"), "Persist the complete clause set under the current claim. "
                 "On retry submit the identical ordered kind and text values. Returned clause IDs go to "
                 "signoffs_submission_track and signoffs_submission_handle, not into resolve."),
            step("handle", {**generation, "dispositions": {"type": "array", "maxItems": 100, "items": disposition}},
                 ("generation", "dispositions"), "After signoffs_submission_resolve, account for every clause at once. "
                 "Call signoffs_submission_track first for tracked work. Correctable clause errors are grouped; "
                 "an authorization failure stops validation. Handling does not close the linked Tasks.",
                 describe_refusal=self.disposition_refusal),
            step("block", {**generation, "reason": _words(2000)}, ("generation", "reason"),
                 "Record why handling cannot continue. Release the claim without clearing the submission.", ""))

    @staticmethod
    def disposition_refusal(_args, fields):
        # The caller is not authorized yet, so this names nothing but positions.
        if any((path + ".").startswith("dispositions.") for path in fields):
            return ("Correct the clause fields in field_errors (dispositions indexes start at 0). "
                    "Use one clause_id from signoffs_submission_resolve per entry and supply the fields for its kind.")
        return None

    def context(self, ctx, args, uow):
        """The context of the Signoff and the submission, for an agent that received it."""
        ctx, row = self.service.notes.context(ctx, args, uow)
        submission = self.view(row, uow, args["submission_id"]) if ctx.principal_kind == "agent" else None
        event = submission and submission["processing"]["event_id"]
        require(event is not None and uow.connection.execute(
            "SELECT 1 FROM inbox_deliveries WHERE event_id=? AND agent_id=?", (event, ctx.principal_id)).fetchone(),
            "Only a current inbox recipient may handle a submission", "forbidden")
        return ctx, submission

    def validate_replay(self, ctx, args, result, uow):
        self.context(ctx, args, uow)

    def prepare(self, operation, ctx, args, uow):
        ctx, _ = self.context(ctx, args, uow)
        return PlanBuilder(ctx, operation, args, "Handle owner submission").build()

    @staticmethod
    def blank(submission):
        payload, preview = submission["payload"], submission["proposal"].get("preview_json") or {}
        return (submission["input_kind"] == "response" and preview.get("input", {}).get("kind") == "acknowledge"
                and not (payload.get("notes", "").strip() or payload.get("selected_choices") or payload.get("answers")))

    @staticmethod
    def claimed(ctx, submission, generation, now):
        state = submission["processing"]
        return ((state["status"], state["claimed_by"], state["generation"]) == ("processing", ctx.principal_id, generation)
                and (state["lease_until"] or "") > now)

    @staticmethod
    def require_claim(ctx, submission, generation, now):
        require(Submissions.claimed(ctx, submission, generation, now), "generation: the claim expired or was superseded. "
                "Wait for a valid signoffs_submission_claim and use its generation", "stale_submission_claim")

    def require_reply(self, ctx, submission, disposition, uow):
        """Refuses a ``reply_id`` that is no answer by an agent, which the owner can see, on the Task or Signoff ``ref``."""
        ref, reply_id = disposition["ref"], disposition.get("reply_id")
        kind, target = ref["type"], ref["id"]
        require(reply_id, "reply_id: supply the exact owner-visible answer ID on ref")

        def read(query, *values):
            return uow.connection.execute(query, values).fetchone()

        if kind == "task":
            linked = linked_task(self.service.app, ctx, target, uow, submission_id=submission.get("id"))
            reply = read("SELECT created_at,recorder_id AS author FROM thread_messages WHERE project_id IS ? AND item_type='task' "
                         "AND item_id=? AND id=? AND kind='comment' AND json_extract(attribution_json,'$.audience')='owner' "
                         "AND json_extract(attribution_json,'$.kind')='self'", linked.ctx.project_id, linked.task_id, reply_id)
        elif kind != "signoff":
            require(False, "ref.type: link the Signoff or Task containing the answer")
        elif reply_id == target:
            require(target != submission["signoff_id"], "reply_id: the source card itself cannot answer; use an agent note "
                    "on the referenced Signoff or a different to-read card as both ref.id and reply_id")
            reply = read("SELECT created_at,proposer_principal_id AS author FROM signoffs WHERE id=? "
                         "AND json_extract(preview_json,'$.input.kind')='acknowledge'", target)
            require(reply, "reply_id: use the ID of an agent note on ref or link a different to-read card as both ref.id and reply_id")
        else:
            reply = read("SELECT created_at,created_by AS author FROM signoff_notes WHERE signoff_id=? AND id=?", target, reply_id)
            if reply:
                said = read_attribution(uow, "signoff", reply_id, reply["author"])
                require(said["attribution"].get("kind") == "self" and said["author_id"] == reply["author"],
                        "reply_id: replace the relay with an agent-authored answer on ref")
        require(reply and reply["author"] != submission["principal_id"] and reply["created_at"] >= submission["created_at"],
                "reply_id: link an owner-visible agent answer on ref at or after submission")
        actor = uow.repository("principals").get(reply["author"])
        require(actor and actor["kind"] == "agent", "reply_id: link an answer authored by an agent, not owner input")

    def validate_disposition(self, ctx, submission, clause, disposition, uow):
        """The ref to a Task gets the id as it is stored."""
        self.service.submission_tasks.validate_disposition(submission["id"], clause, disposition, uow)
        kind, ref = disposition["kind"], disposition.get("ref")
        if kind == "no_action":
            faults = [] if disposition.get("reason") else ["reason: explain why no action is needed"]
            faults += ["ref: omit it for no_action"] if ref else []
            if clause["kind"] != "informational":
                faults = ["kind: no_action is only for informational clauses; account for the request or question "
                          "with tracked, answered or waiting"]
            return require(not faults, "; ".join(faults))
        require(kind != "waiting" or ref and ref["type"] == "signoff",
                "ref: link a different pending Signoff with type=signoff and its id")
        require(kind != "answered" or ref, "ref: link the Task or Signoff containing the answer (type and id); "
                "supply the exact owner-visible reply_id")
        # The right to the target comes before any look at a reply.
        if ref is not None and ref["type"] == "task":
            target = linked_task(self.service.app, ctx, ref["id"], uow, submission_id=submission["id"])
            target.read(uow)
            disposition["ref"] = {"type": "task", "id": target.task_id}
        else:
            self.service.notes.references(ctx, [ref], uow)
        if kind == "answered":
            self.require_reply(ctx, submission, disposition, uow)
        elif kind == "waiting":
            target = self.service._row(ctx, ref["id"], uow)
            require(target["state"] == "pending" and not target["superseded_by_id"] and target["id"] != submission["signoff_id"],
                    "ref.id: use a different pending, unsuperseded Signoff")

    def validate_dispositions(self, ctx, submission, dispositions, uow):
        """Refuses once for all that the caller can correct, and at once where access is denied, without a word of other clauses.
        A disposition accepted earlier has to come back unchanged and is not judged again."""
        state = submission["processing"]
        require(state["clauses"] is not None, "clauses: run signoffs_submission_resolve with every point first", "submission_unresolved")
        # Tracked ones are stored before the first handling, so they are always judged. Where a record says its lasting rule went
        # (``inbox_resolve``) is kept by ``finish`` and is not sent back here.
        accepted = {entry["clause_id"]: {key: value for key, value in entry.items() if key != "rule"}
                    for entry in state["dispositions"] or () if entry["kind"] not in (REOPENED, "tracked")}
        given = {clause["id"]: [] for clause in state["clauses"]}
        unknown = [str(index) for index, entry in enumerate(dispositions) if entry["clause_id"] not in given]
        for entry in dispositions:
            given.get(entry["clause_id"], []).append(entry)
        faults, code = defaultdict(list), "submission_unresolved" if unknown else None
        for clause in state["clauses"]:
            identity = clause["id"]
            try:
                if len(given[identity]) != 1:
                    action = "remove duplicates" if given[identity] else "add the missing disposition"
                    raise DomainError("submission_unresolved", f"clause_id: {action}; supply exactly one disposition")
                entry = given[identity][0]
                if identity not in accepted:
                    self.validate_disposition(ctx, submission, clause, entry, uow)
                    continue
                require(entry == accepted[identity], f"Clause {identity}: a disposition accepted earlier cannot be changed; "
                        "send it again exactly as stored (signoffs_get shows it)", "idempotency_conflict")
                self.service.submission_tasks.validate_disposition(submission["id"], clause, entry, uow)
            except DomainError as error:
                if error.code in ("forbidden", "policy_denied", "record_moved"):
                    raise DomainError(error.code, f"Clause {identity}: ref: check access and scope before retrying. {error.message}",
                                      retryable=error.retryable, field_errors=error.field_errors,
                                      current_revision=error.current_revision, details=error.details) from error
                if error.code not in _FAULTS:
                    raise
                code = error.code if code is None or error.code == "submission_unresolved" else code
                faults["ref.id: verify the target is readable in this scope" if error.code == "not_found" else error.message].append(identity)
        if code:
            lines = [f"Clause {ids[0]}: {message}" if len(ids) == 1 else f"{message} (Clauses: {', '.join(ids)})"
                     for message, ids in faults.items()]
            if unknown:
                lines.append(f"dispositions indexes {', '.join(unknown)} (zero-based): unknown clause_id; "
                             "use only IDs returned by signoffs_submission_resolve")
            raise DomainError(code, "\n".join(lines))

    @staticmethod
    def numbered(identity, clauses, start=0):
        return [{**clause, "id": f"{identity}:{index}", "followup_key": f"{identity}:{index}"} for index, clause in enumerate(clauses, start)]

    def append_clauses(self, ctx, submission, clauses, uow):
        """The stored clause for each given one, after those that were missing are added at the end. ``submission`` is what
        ``context`` returned. A handled submission that gains a clause is pending again."""
        for clause in clauses:
            require(clause.keys() == {"kind", "text"} and clause["kind"] in CLAUSE_KINDS and isinstance(clause["text"], str)
                    and 1 <= len(clause["text"]) <= CLAUSE_TEXT_LIMIT, "Each clause needs a known kind and a bounded text")
        identity = submission["id"]
        # An earlier call in this transaction may have changed it.
        submission = self.view({"id": submission["signoff_id"]}, uow, identity)
        state = submission["processing"]
        first = state["clauses"] is None
        if first or state["status"] == "processing":
            self.require_claim(ctx, submission, state["generation"], self.service.clock())
        require(clauses or not first, "The first clause set cannot be empty")
        stored = state["clauses"] or []
        known = {}
        for clause in stored:
            known.setdefault(_clause_key(clause), clause)
        added = [{"kind": kind, "text": text} for kind, text in dict.fromkeys(map(_clause_key, clauses)) if (kind, text) not in known]
        # One handling accounts for all of them, so together they keep the limit of one resolve.
        require(len(stored) + len(added) <= CLAUSE_LIMIT, f"A submission holds at most {CLAUSE_LIMIT} clauses")
        if added:
            added = self.numbered(identity, added, len(stored))
            known |= {_clause_key(clause): clause for clause in added}
            again = {"status": "pending", "handled_at": None, "claimed_by": None, "lease_until": None, "blocker": None}
            _set(uow, identity, clauses_json=json.dumps(stored + added), **(again if state["status"] == "handled" else {}))
        return [known[_clause_key(clause)] for clause in clauses]

    def claim(self, ctx, submission, handler_version, lease_seconds, uow):
        """Takes the submission, or an expired claim of it, under the next generation."""
        state, now = submission["processing"], self.service.clock()
        require(state["status"] != "processing" or (state["lease_until"] or "") <= now,
                "A live handler owns this submission; wait for lease_until", "submission_claimed", retryable=True)
        until = utc_text(datetime.fromisoformat(now) + timedelta(seconds=lease_seconds))
        uow.connection.execute("UPDATE signoff_submission_state SET status='processing',generation=generation+1,claimed_by=?,"
                               "lease_until=?,handler_version=?,last_attempt_at=?,blocker=NULL WHERE submission_id=?",
                               (ctx.principal_id, until, handler_version, now, submission["id"]))

    @staticmethod
    def release(submission, uow):
        """Gives an unfinished submission back before its lease ends."""
        uow.connection.execute("UPDATE signoff_submission_state SET status='pending',claimed_by=NULL,lease_until=NULL "
                               "WHERE submission_id=? AND status='processing'", (submission["id"],))

    @staticmethod
    def record_disposition(submission_id, disposition, uow):
        """Stores the disposition of one clause, in the place of a reopened marker but of nothing else."""
        stored = json.loads(uow.connection.execute("SELECT dispositions_json FROM signoff_submission_state WHERE submission_id=?",
                                                   (submission_id,)).fetchone()[0] or "[]")
        clause = disposition["clause_id"]
        kept = [entry for entry in stored if entry["clause_id"] != clause or entry["kind"] != REOPENED]
        prior = [entry for entry in kept if entry["clause_id"] == clause]
        require(prior[:1] in ([], [disposition]), "The clause already has a different disposition", "idempotency_conflict")
        _set(uow, submission_id, dispositions_json=json.dumps(kept if prior else [*kept, disposition]))

    def finish(self, submission, dispositions, uow):
        """Handled, which also acknowledges the deliveries that were received before."""
        now = self.service.clock()
        rules = {entry["clause_id"]: entry["rule"] for entry in submission["processing"]["dispositions"] or () if "rule" in entry}
        dispositions = [{**entry, "rule": rules[entry["clause_id"]]} if entry["clause_id"] in rules else entry
                        for entry in dispositions]
        _set(uow, submission["id"], status="handled", dispositions_json=json.dumps(dispositions), handled_at=now, lease_until=None)
        uow.connection.execute("UPDATE inbox_deliveries SET acknowledged_at=? WHERE event_id=? AND acknowledged_at IS NULL "
                               "AND outcome IS NOT NULL", (now, submission["processing"]["event_id"]))

    def apply(self, ctx, plan, uow):
        args, step = plain(plan.arguments), plan.operation_name.removeprefix("signoffs_submission_")
        ctx, submission = self.context(ctx, args, uow)
        identity, state = submission["id"], submission["processing"]
        require(state["status"] != "handled", "Submission is already handled; check submission_id and do not resubmit", "invalid_transition")
        if step == "claim":
            self.claim(ctx, submission, args["handler_version"], args.get("lease_seconds", 300), uow)
        else:
            self.require_claim(ctx, submission, args["generation"], self.service.clock())
        if step == "resolve":
            require(args["clauses"] or self.blank(submission),
                    "clauses: supply every point; only a blank acknowledgment may omit all clauses")
            clauses = self.numbered(identity, args["clauses"])
            require(state["clauses"] in (None, clauses), "clauses: use signoffs_get with submission_id and repeat the "
                    "same ordered kind and text values; do not copy clause IDs into resolve", "idempotency_conflict")
            _set(uow, identity, clauses_json=json.dumps(clauses))
        elif step == "block":
            _set(uow, identity, status="blocked", blocker=args["reason"], lease_until=None)
        elif step == "handle":
            self.validate_dispositions(ctx, submission, args["dispositions"], uow)
            self.finish(submission, args["dispositions"], uow)
        return {"submission": self.view({"id": submission["signoff_id"]}, uow, identity)}
