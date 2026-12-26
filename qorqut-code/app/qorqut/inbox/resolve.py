from dataclasses import replace
import json
from types import SimpleNamespace
from typing import NamedTuple

from pydantic import TypeAdapter, ValidationError
from qorqut_operations.application.plans import DATE, IDENTITY, PlanBuilder, TEXT, UUID, schema
from qorqut_operations.application.registry import OperationDescriptor
from qorqut_operations.contracts import DomainError, OperationResult, canonical_hash, plain
from qorqut_operations.inbox import intake
from qorqut_operations.inbox.event_ids import EVENT_ID, names as event_names
from qorqut_operations.inbox.intake_ledger import IntakeLedger
from qorqut_operations.records import public_ids
from qorqut_operations.records.public_inputs import inbox_event_id
from qorqut_operations.signoffs.dependencies import REOPENED
from qorqut_operations.signoffs.submissions import CLAUSE_LIMIT
from qorqut_operations.signoffs.task_links import linked_task
from qorqut_operations.tasks.outcomes import WHEN

from qorqut.domains.clause_rules import ENDED, ClauseRules, not_in_chat
from qorqut.inbox import lasting_rule, pending_replies
from qorqut.intake_contracts import (ACCEPTED_VERSIONS, CLAUSE_PATTERN, CLAUSE_TEXT_MAX, EVIDENCE_KINDS, ITEM_KINDS, REF_TYPES,
                                     SCHEMA_VERSION, SOURCE_KINDS, TASK_STATES, TASK_TYPES, Item)
from qorqut.reminders.service import savepoint

NAME = "inbox_resolve"
SUBMISSION = "signoff_submission"
# The server's claim lasts one transaction; the lease only bounds a claim never released.
HANDLER, LEASE_SECONDS = "inbox-resolve-v1", 300
SERVER_RETRIES = 3
OUTCOME_FIELDS = ("description", "evidence_requirement", "next_actor_id", "next_check_at")
REQUIRED = {"result": ("evidence",), "answer": (), "track": OUTCOME_FIELDS, "dependency": (*OUTCOME_FIELDS, "ref"),
            "blocker": (*OUTCOME_FIELDS, "blocker"), "information": ()}
CLAUSE_KINDS = {"information": "informational", "answer": "question"}
WORK = frozenset({"track", "dependency", "blocker"})
# Kinds that record how the owner was told, the ways to say it, and what only says more about it.
TOLD_KINDS = frozenset({"result", "blocker"})
TOLD = ("reply_id", "pending_reply", "not_needed")
TELLING = frozenset({*TOLD, "same_reply"})
# Refusals about the whole call or the storage, never about one item.
WHOLE_CALL = frozenset({"busy", "revision_conflict", "maintenance", "storage_error", "storage_configuration",
                        "context_refresh_required", "invalid_principal", "invalid_result", "operation_unavailable"})
ONLY_ORDUBASHY = ("Only the current Ordubashy may link owner input to a Task, for an input the owner sent. Record a result, an "
                  "answer, information, or a dependency with only a ref to a pending Signoff.")
ALREADY = "This clause already has a different record. It was not changed."
NEEDS = {"evidence": "the kind and ID of what proves it", "reply_id": "the ID of your answer", "ref": "the record it waits on",
         "task_id": "an open Task you may link (or task for a new one)", "description": "what has to be done",
         "evidence_requirement": "what will prove it", "next_actor_id": "the active person or agent who acts next",
         "next_check_at": "a time still to come", "blocker": "what stops the work",
         "rule": "{id} of a timeline decision or of the preference_set Signoff you filed, or {one_time: true}"}
DESCRIPTION = (
    "Record what one inbox event asks for and what became of each ask, in one call. Read it first with "
    "inbox_list(event_id) and send its source_version as expected_version. Only Ordubashy may name an owner message instead, "
    "with source: its kind and the id conversation_history_search shows (no expected_version). One item per ask. "
    "An item without clause starts "
    "a new one and needs text, a label in your own words; clause: cN names a stored one. Kinds: result (done, with "
    "evidence that belongs to this request: an Action naming its card, Task, link or ID, whatever the work was; the receipt "
    "or verified outcome of a change to its card or Task; or a reply), answer (reply_id of your chat reply, card note, "
    "to-read card or for_owner Task comment; pending_reply: true when this turn's chat reply is the answer), "
    "track (a Task and its required outcome), dependency (waits on ref), blocker "
    "(needs someone to act), information (nothing to act on). A result or blocker also says how the owner was told: reply_id, "
    "pending_reply: true (this turn's chat reply), or not_needed: true when there is nothing to tell (a plain approval carried "
    "out, a remark, a click). Without one it is stored and the receipt says untold; once he is told, send clause, kind and one "
    "of these. When one reply answers or tells of several messages, name the others in same_reply (event_id or source id), "
    "else it counts for none of them. track, dependency and blocker take task_id or a new task and are "
    "Ordubashy's; another agent may send a dependency with only a ref to a Signoff. "
    "Send complete: true once every ask of the message has an item; the event is handled when all of them are valid. "
    "An ask that holds a lasting rule of the owner also says where the rule went, once you filed it: rule: {id}; "
    "rule: {one_time: true} when it is meant for this case only. "
    "A message with no ask is closed with one information item and complete: true. The receipt lists saved, remaining, "
    "missing and conflicts. A refused item makes the answer an error that says why and what is accepted; what is in saved "
    "stays saved: send only the refused items again. With no items and no complete it returns "
    "the receipt and changes nothing. An event with no owner message needs no items and is acknowledged. Recording never "
    "approves, sends or executes anything.")

TASK = schema({"title": {"type": "string", "minLength": 1, "maxLength": 1000}, "task_type": {"enum": list(TASK_TYPES)},
               "overview": {"type": "string", "maxLength": 20000}, "status": {"enum": list(TASK_STATES)},
               "assignee_ids": {"type": "array", "items": UUID, "maxItems": 100}, "due": DATE}, ("title",))
ITEM = schema({
    "kind": {"enum": list(ITEM_KINDS)},
    "clause": {"type": "string", "pattern": CLAUSE_PATTERN},
    "text": {"type": "string", "minLength": 1, "maxLength": CLAUSE_TEXT_MAX},
    "evidence": schema({"kind": {"enum": list(EVIDENCE_KINDS)}, "id": IDENTITY}, ("kind", "id")),
    "reply_id": IDENTITY, "pending_reply": {"const": True}, "not_needed": {"const": True},
    "same_reply": {"type": "array", "items": {"anyOf": [{"type": "integer", "minimum": 1}, IDENTITY]}, "maxItems": 20},
    "task_id": IDENTITY, "task": TASK, "description": TEXT, "evidence_requirement": TEXT, "next_actor_id": IDENTITY,
    "next_check_at": WHEN, "due": DATE, "outcome_key": IDENTITY,
    "ref": schema({"type": {"enum": list(REF_TYPES)}, "id": IDENTITY}, ("type", "id")), "blocker": TEXT,
    "rule": schema({"id": IDENTITY, "one_time": {"const": True}})}, ("kind",))
ARGUMENTS = schema({
    "scope": {"enum": ["project", "global"]}, "schema_version": {"enum": list(ACCEPTED_VERSIONS)}, "event_id": EVENT_ID,
    "source": schema({"kind": {"enum": list(SOURCE_KINDS)}, "id": IDENTITY}, ("kind", "id")),
    "expected_version": {"type": "integer", "minimum": 1}, "items": {"type": "array", "maxItems": 100, "items": ITEM},
    "complete": {"type": "boolean"}})
_ITEM_MODEL = TypeAdapter(Item)


class Entry:

    def __init__(self, index, given):
        self.given, self.kind = given, given["kind"]
        self.lacking = [name for name in REQUIRED[self.kind] if name not in given]
        if self.kind == "answer" and not {"reply_id", "pending_reply"} & set(given):
            self.lacking.append("reply_id")
        if self.kind in WORK and not {"task_id", "task"} & set(given):
            self.lacking.append("task_id")
        self.item, self.clause, self.reported, self.not_told = None, None, False, None
        # A replay marker: the same content, however the clause was named, the owner told and the rule filed.
        told = TELLING if self.kind in TOLD_KINDS else {"same_reply"}
        self.mark = canonical_hash({key: value for key, value in given.items()
                                    if key not in {"clause", "text", "rule", *told}})
        where = f"items[{index}] ({self.kind})"
        if "clause" not in given and "text" not in given:
            raise DomainError("validation_error", f"{where}: name a stored clause, or give text to start a new one")
        if self.kind in TOLD_KINDS and sum(name in given for name in TOLD) > 1:
            raise DomainError("validation_error", f"{where}: give one of reply_id, pending_reply or not_needed")
        try:
            self.item = _ITEM_MODEL.validate_python(given)
        except ValidationError as error:
            found = error.errors(include_input=False, include_url=False)
            wrong = [one for one in found if one["type"] != "missing"
                     and not (one["type"] == "value_error" and self.lacking)]
            if wrong or not self.lacking:
                first = (wrong or found)[0]
                path = ".".join(str(part) for part in first["loc"][1:])
                raise DomainError("validation_error", f"{where}{': ' + path if path else ''}: {first['msg']}") from error


class Refused(NamedTuple):
    """Why an item is not stored: the ``fields`` it lacks, none for a conflict."""

    reason: str
    fields: tuple = ()


def lacks(fields, why=""):
    """``why``, when given, already explains evidence, reply or ref."""
    explained = {"evidence", "reply_id", "ref"} if why else set()
    needs = (f"{name} must be {NEEDS[name]}." for name in fields if name not in explained)
    return Refused(" ".join(filter(None, [why, *needs])), tuple(fields))


class ItemMissing(Exception):
    def __init__(self, field):
        self.field = field


def clause_name(clause):
    return "c%d" % (int(clause["id"].rsplit(":", 1)[1]) + 1)


def item_refusal(error, uow):
    if error.retryable or error.code in WHOLE_CALL:
        raise error
    if twin := (error.details or {}).get("existing_task_id"):
        twin = public_ids.public_for(uow.connection, twin) or twin
        return Refused(f"An open Task with this title already exists: link it with task_id {twin}, or give the new one another title.")
    return Refused(f"{error.code}: {error.message}"[:2000])


class Record:
    """One owner message's clauses and their records; ``state`` is the mapping that holds both."""

    @property
    def clauses(self):
        return self.state["clauses"] or []

    @property
    def dispositions(self):
        return self.state["dispositions"] or []


class Submitted(Record):
    """A Signoff submission: its own handling state, written under the server's claim. ``tasks``: may link Tasks."""

    def __init__(self, signoffs, ctx, view, uow, *, tasks):
        self.signoffs, self.submissions, self.ctx, self.uow, self.tasks = signoffs, signoffs.submissions, ctx, uow, tasks
        self.judged, self.source = view, (SUBMISSION, view["id"])
        self.ledger = IntakeLedger(uow)

    state = property(lambda self: self.judged["processing"])

    def refresh(self):
        self.judged = self.submissions.view({"id": self.judged["signoff_id"]}, self.uow, self.source[1])

    @property
    def name(self):
        return public_ids.public_for(self.uow.connection, self.source[1]) or self.source[1]

    def found(self):
        return intake.submission(self.uow, self.source[1])

    def claim(self):
        self.submissions.claim(self.ctx, self.judged, HANDLER, LEASE_SECONDS, self.uow)
        self.refresh()

    def open(self):
        if self.state["status"] != "handled":
            self.claim()
        return self.ledger.ensure(self.source, self.judged["principal_id"], self.judged["created_at"],
                                  self.judged["proposal"]["review_project_id"])

    def append(self, clauses):
        stored = self.submissions.append_clauses(self.ctx, self.judged, clauses, self.uow)
        self.refresh()
        if self.state["status"] == "pending":  # a handled input gained a clause
            self.claim()
        return stored

    def source_ref(self, clause):
        return self.signoffs.submission_tasks.source(self.judged, clause)

    def track(self, clause, task_id, outcome_id, mark):
        self.signoffs.submission_tasks.bind(self.ctx, self.judged, clause, task_id, outcome_id, mark, self.uow)

    def put(self, disposition):
        self.submissions.record_disposition(self.source[1], disposition, self.uow)

    def retell(self, disposition):
        kept = [disposition if found["clause_id"] == disposition["clause_id"] else found
                for found in pending_replies.stored(self.uow, self.source)]
        self.uow.connection.execute("UPDATE signoff_submission_state SET dispositions_json=? WHERE submission_id=?",
                                    (json.dumps(kept), self.source[1]))

    def binding(self, clause_id):
        return self.signoffs.submission_tasks.binding(self.uow, self.source[1], clause_id)

    def settle(self, whole):
        """Finish it when ``whole``, else release the claim; True when this call handled it."""
        if self.state["status"] != "processing":
            return False
        if not whole:
            self.submissions.release(self.judged, self.uow)
            return False
        given = {disposition['clause_id']: disposition for disposition in self.dispositions}
        for clause in self.clauses:
            if clause['id'] in given:
                self.signoffs.submission_tasks.validate_disposition(self.judged['id'], clause, given[clause['id']], self.uow)
        self.submissions.finish(self.judged, self.dispositions, self.uow)
        return True


class Message(Record):

    tasks = True

    def __init__(self, signoffs, ctx, source, written, uow):
        self.signoffs, self.ctx, self.source, self.written, self.uow = signoffs, ctx, source, written, uow
        self.name, self.ledger, self.judged = source[1], IntakeLedger(uow), None

    state = property(lambda self: self.judged)

    def refresh(self):
        row = self.ledger.get(self.source)
        self.judged = {**row, "clauses": row["clauses_json"], "dispositions": row["dispositions_json"]}

    def found(self):
        return intake.owner_message(self.uow, self.source)

    def open(self):
        self.ledger.ensure(self.source, self.written["owner"], self.written["at"], self.written["project_id"])
        self.refresh()
        return self.judged

    def save(self, changes):
        self.ledger.save(self.judged, changes, self.ledger.get(self.source)["revision"])
        self.refresh()

    def append(self, clauses):
        """The stored clause of each given one; an equal clause is stored once, a new one reopens the message."""
        kept = list(self.clauses)
        saved = {(clause["kind"], clause["text"]): clause for clause in reversed(kept)}
        for clause in clauses:
            if (clause["kind"], clause["text"]) not in saved:
                saved[clause["kind"], clause["text"]] = {**clause, "id": f"{self.source[1]}:{len(kept)}"}
                kept.append(saved[clause["kind"], clause["text"]])
        if len(kept) > CLAUSE_LIMIT:
            raise DomainError("validation_error", f"An owner message holds at most {CLAUSE_LIMIT} clauses")
        if len(kept) > len(self.clauses):
            self.save({"clauses_json": kept, "handled_at": None})
        return [saved[clause["kind"], clause["text"]] for clause in clauses]

    def source_ref(self, clause):
        return f"{self.source[0].replace('_', '-')}:{self.source[1]}#clause:{clause_name(clause)}"

    def track(self, clause, task_id, outcome_id, mark):
        self.put({"clause_id": clause["id"], "kind": "tracked", "ref": {"type": "task", "id": task_id},
                  "outcome_id": outcome_id, "definition": mark})

    def put(self, disposition):
        self.save({"dispositions_json": [*(entry for entry in self.dispositions
                                           if entry["clause_id"] != disposition["clause_id"]), disposition]})

    retell = put

    def binding(self, clause_id):
        return None

    def settle(self, whole):
        if not whole or self.judged["handled_at"]:
            return False
        self.save({"handled_at": self.signoffs.clock()})
        return True


class InboxResolve:
    def __init__(self, inbox, signoffs, owner_inputs):
        self.inbox, self.signoffs, self.owner_inputs, self.app = inbox, signoffs, owner_inputs, inbox.app

    def register(self):
        self.app.registry.register(OperationDescriptor(
            NAME, ARGUMENTS, supports_signoff=False, scope_kinds=frozenset({"project", "global"}),
            global_capability="read_global_context", takes_revision=False, server_retries=SERVER_RETRIES,
            resolve_namespace=lambda ctx, args: "global" if ctx.project_id is None else "project:" + ctx.project_id,
            description=DESCRIPTION, prepare=self.prepare, apply=self.apply, replay_validator=self.validate_replay,
            project_result=self.refused))
        return self

    def prepare(self, ctx, args, options, uow):
        ctx = self.inbox.context(ctx, uow)
        self.entries(args)
        self.target(ctx, args, uow)
        return PlanBuilder(ctx, NAME, args, "Record what an owner message or inbox event asks for", clock=self.inbox.clock,
                           namespace="project:" + ctx.project_id if ctx.project_id else "global",
                           affected_scope={"kind": "project", "project_id": ctx.project_id} if ctx.project_id
                           else {"kind": "global"}).build()

    def validate_replay(self, ctx, args, result, uow):
        self.target(self.inbox.context(ctx, uow), args, uow)

    @staticmethod
    def entries(args):
        return [Entry(index, plain(given)) for index, given in enumerate(args.get("items") or ())]

    def target(self, ctx, args, uow):
        """``(event row or None, its owner message or None)``, both readable by this caller now."""
        source = args.get("source")
        if (args.get("event_id") is None) == (source is None):
            raise DomainError("validation_error", "Give exactly one of event_id or source")
        if source is None:
            event_id = args["event_id"]
        elif args.get("expected_version") is not None:
            raise DomainError("validation_error", "Leave expected_version out with source: an owner message never changes")
        elif source["kind"] != SUBMISSION:
            return None, self.message(ctx, (source["kind"], source["id"]), uow)
        else:
            found = public_ids.resolve(uow.connection, source["id"])
            event = uow.connection.execute("SELECT event_id FROM signoff_submission_state WHERE submission_id=?",
                                           (found[1] if found else source["id"],)).fetchone()
            event_id = event and event["event_id"]
        row = self.event(ctx, event_id, uow)
        return row, self.carried(ctx, row, uow)

    def event(self, ctx, event_id, uow):
        row = uow.connection.execute("SELECT e.* FROM inbox_events e JOIN inbox_deliveries d ON d.event_id=e.id "
                                     "WHERE d.agent_id=? AND e.id=?", (ctx.principal_id, event_id)).fetchone()
        if row is None or not self.inbox.event_visible(ctx, row, uow):
            raise DomainError("not_found", "Inbox item is unavailable")
        return row

    def carried(self, ctx, row, uow):
        ordubashy = intake.keeps_ledger(ctx, uow)
        named = uow.connection.execute(
            "SELECT p.id,p.signoff_id,s.review_project_id FROM signoff_submission_state t JOIN signoff_submissions p "
            "ON p.id=t.submission_id JOIN signoffs s ON s.id=p.signoff_id WHERE t.event_id=?", (row["id"],)).fetchone()
        if named is not None:
            project = named["review_project_id"]
            ctx, view = self.signoffs.submissions.context(
                replace(ctx, project_id=project, review_project_id=project),
                {"scope": "project" if project else "global", "signoff_id": named["signoff_id"],
                 "submission_id": named["id"]}, uow)
            owners = view["principal_kind"] == "human" and view["principal_role"] in ("owner", "project_owner")
            return Submitted(self.signoffs, ctx, view, uow, tasks=ordubashy and owners)
        record = intake.owner_record(self.inbox, row, uow) if ordubashy else None
        if record is None:
            return None
        if len(record["notes"]) > 1:
            raise DomainError("validation_error", "This event carries several owner messages. Resolve each by its own source, "
                              f"with kind {record['kind']} and id: " + ", ".join(note["id"] for note in record["notes"]))
        return self.message(ctx, (record["kind"], record["notes"][0]["id"]), uow)

    def message(self, ctx, source, uow):
        """The message in the scope it was written in; only the current Ordubashy gets past ``named``."""
        written = self.owner_inputs.named(ctx, *source, uow)
        project = written["project_id"]
        selected = self.app.current_context(replace(ctx, project_id=project, review_project_id=project), uow)
        return Message(self.signoffs, selected, source, written, uow)

    @staticmethod
    def refused(result):
        """A call with refused items answers as an error after saving the others; the warnings keep a replay alike."""
        if result.status != "ok" or not result.warnings:
            return result
        error = DomainError("items_refused", "Not recorded: " + " ".join(result.warnings) + " The event is "
                            f"{result.data['event_state']}. What is in saved stays saved: send only the refused items again.")
        return replace(result, status="error", error=error.to_dict(), warnings=())

    def apply(self, ctx, plan, uow):
        uow.require_write()
        args = plain(plan.arguments)
        ctx = self.inbox.context(ctx, uow)
        entries = self.entries(args)
        row, record = self.target(ctx, args, uow)
        if record is None:
            return self.notification(ctx, row, entries, args, uow)
        return self.resolve(ctx, row, record, entries, args, uow)

    def notification(self, ctx, row, entries, args, uow):
        if entries:
            raise DomainError("validation_error", "This event carries no words of the owner: send it without items. What the "
                              "owner wrote elsewhere is recorded with source instead of event_id: its kind (owner_chat, "
                              "owner_thread or owner_note) and the id conversation_history_search shows."
                              if intake.keeps_ledger(ctx, uow) else
                              "This event is only a notification for you: send it without items. Only the "
                              "current Ordubashy records what an owner note or thread asks for.")
        receipt = {"schema_version": SCHEMA_VERSION, "saved": [], "remaining": [], "missing": [], "conflicts": []}
        acknowledged = uow.connection.execute("SELECT acknowledged_at FROM inbox_deliveries WHERE agent_id=? AND event_id=?",
                                              (ctx.principal_id, row["id"])).fetchone()[0]
        self.check_version(intake.version(row, None), args,
                           {**receipt, "event_state": "handled" if acknowledged else "open"})
        self.acknowledge(ctx, row["id"], uow)
        return {**receipt, "event_state": "handled"}

    def acknowledge(self, ctx, event, uow):
        uow.connection.execute("UPDATE inbox_deliveries SET acknowledged_at=?,outcome=COALESCE(outcome,'') "
                               "WHERE agent_id=? AND event_id=? AND acknowledged_at IS NULL",
                               (self.signoffs.clock(), ctx.principal_id, event))

    @staticmethod
    def check_version(current, args, receipt):
        if current is not None and args.get("expected_version") != current:
            raise DomainError("stale_version", "Read the event again with inbox_list(event_id) and send its source_version as "
                              "expected_version. Nothing was saved.",
                              details={"current_version": current, "receipt": receipt, "cause": "revision_conflict"})

    def resolve(self, ctx, row, record, entries, args, uow):
        version = None
        if "source" not in args:
            version = intake.version(row, record.found() if isinstance(record, Submitted) else None)
            self.check_version(version, args, self.receipt(record, uow))
        complete = bool(args.get("complete"))
        if not entries and not (complete and record.found()["clauses"]):
            return self.offer(row, version, record, args, uow)
        # A lasting rule is pointed out once: by the call that stores the first clauses, unless an item names its rule.
        unsaid = not record.found()["clauses"] and not any("rule" in entry.given for entry in entries)
        ledger_row = record.open()
        new = [entry for entry in entries if "clause" not in entry.given]
        if new:
            clauses = record.append([{"kind": CLAUSE_KINDS.get(entry.kind, "request"), "text": entry.given["text"]}
                                     for entry in new])
            for entry, clause in zip(new, clauses):
                entry.clause = clause
            ledger_row = record.ledger.get(record.source)
        if complete and ledger_row["completed_at"] is None:
            record.ledger.save(ledger_row, {"completed_at": self.signoffs.clock(), "completed_by": ctx.principal_id},
                               ledger_row["revision"])
        missing, conflicts, reasons = [], [], []
        for entry in entries:
            refused = self.item(record, entry, uow)
            if refused is not None:
                name = {"clause": entry.given["clause"] if entry.clause is None else clause_name(entry.clause),
                        "kind": entry.kind}
                if refused.fields:
                    missing.append({**name, "fields": list(refused.fields)})
                else:
                    conflicts.append({**name, "reason": refused.reason})
                reasons.append(f"{name['clause']} ({entry.kind}): {refused.reason}")
            record.refresh()
        record.refresh()
        valid = {found["clause_id"] for found in record.dispositions if intake.recorded(found)}
        whole = bool(record.ledger.get(record.source)["completed_at"] and record.clauses
                     and all(clause["id"] in valid for clause in record.clauses))
        if record.settle(whole):
            self.close(ctx, row, record, uow)
        receipt = self.receipt(record, uow, missing, conflicts, entries)
        if unsaid and record.clauses and self.tells(record, uow):
            receipt.update(lasting_rule.line(self.owner_words(ctx, record, uow)))
        return OperationResult.ok(receipt, warnings=reasons) if reasons else receipt

    def close(self, ctx, row, record, uow):
        if isinstance(record, Submitted):
            self.acknowledge(ctx, row["id"], uow)
            return
        for event, found in intake.events_of(self.inbox, ctx, record.source, uow):
            if intake.record_status(uow, found) == "handled":
                self.acknowledge(ctx, event["id"], uow)

    def item(self, record, entry, uow):
        """Save one item: None when stored, else why it is refused."""
        if entry.clause is None:
            place = int(entry.given["clause"][1:])
            if place > len(record.clauses):
                return Refused("There is no such clause. Leave clause out and give text to start a new one.")
            entry.clause = record.clauses[place - 1]
        clause, kind = entry.clause, entry.kind
        rule = entry.given.get("rule")
        if rule and "id" in rule and not lasting_rule.filed(uow, rule["id"]):
            return lacks(["rule"])
        stored = next((found for found in record.dispositions
                       if found["clause_id"] == clause["id"] and found["kind"] != REOPENED), None)
        # A waiting answer is no decision yet: the reply itself may be named instead.
        if stored is not None and not ("pending_reply" in stored and kind == "answer" and "reply_id" in entry.given):
            if not (self.only_adds(entry, stored) or self.same(record, entry, stored)):
                return Refused(ALREADY)
            self.retell(record, entry, stored, uow)
            self.keep_rule(record, entry)
            return None
        informational = clause["kind"] == "informational"
        if kind in WORK and informational:
            return Refused("This clause is recorded as information. Start a new clause for the work.")
        if kind == "information" and not informational:
            return Refused("This clause asks for something. Record its result, answer, Task, dependency or blocker.")
        if kind in WORK and not record.tasks and not self.waits_only(entry):
            return Refused(ONLY_ORDUBASHY)
        refused = self.judged(record, entry, uow)
        if refused is None:
            try:
                with savepoint(uow, "inbox_resolve_item"):
                    self.save(record, entry, uow)
                    self.keep_rule(record, entry)
            except ItemMissing as error:
                refused = lacks([error.field])
            except DomainError as error:
                refused = item_refusal(error, uow)
        prefix = clause_name(clause) + ":"
        if refused is None:
            for key in record.ledger.get(record.source)["refusals_json"]:
                if key.startswith(prefix):
                    record.ledger.clear_refusal(record.source, key)
        elif refused.fields:
            record.ledger.record_refusal(record.source, prefix + kind, refused.fields)
        return refused

    @staticmethod
    def waits_only(entry):
        return (entry.kind == "dependency" and set(entry.given) <= {"kind", "clause", "text", "ref", "rule"}
                and entry.given.get("ref", {}).get("type", "signoff") == "signoff")

    def judged(self, record, entry, uow):
        rules = ClauseRules(self.signoffs, record.ctx, record.judged, uow, link_task=linked_task)
        if not record.tasks and entry.kind == "dependency":
            ref = entry.given.get("ref")
            if not ref:
                return lacks(["ref"])
            return None if rules.waits_on(SimpleNamespace(ref=SimpleNamespace(**ref))) else lacks(["ref"], ENDED)
        if entry.given.get("task_id"):
            # The rules only call the Task unusable; this also says which link rule it broke.
            try:
                linked_task(self.app, record.ctx, entry.given["task_id"], uow, submission_id=record.source[1])
            except DomainError as error:
                return item_refusal(error, uow)
        if entry.lacking:
            return lacks(entry.lacking)
        if entry.kind == "answer" and entry.given.get("pending_reply") and not (
                isinstance(record, Message) and record.written["agent_id"] == record.ctx.principal_id):
            # The host sees only the replies of the caller's own chat.
            return lacks(["reply_id"], not_in_chat(record.source[0]))
        verdict = rules.judge(entry.item, None)
        entry.reported = verdict.reported
        return None if verdict.status == "accepted" else lacks(dict.fromkeys(verdict.reasons), verdict.why)

    @staticmethod
    def same(record, entry, stored):
        given = entry.given
        if intake.EARLIER_ASKS[stored["kind"]] != entry.kind:
            return False
        if entry.kind == "information":
            return True
        if entry.kind == "result":
            return given.get("evidence") == stored.get("evidence")
        if entry.kind == "answer":
            # A repeated pending answer also matches one whose reply the host has since filled in.
            return "pending_reply" in given if "reply_id" not in given else given["reply_id"] == stored.get("reply_id")
        if "definition" in stored:
            return stored["definition"] == entry.mark
        if entry.kind == "track":
            link = record.binding(stored["clause_id"])
            return link is not None and link["definition_hash"] == entry.mark
        return InboxResolve.waits_only(entry) and given.get("ref") == stored.get("ref")

    def save(self, record, entry, uow):
        given, clause, followups = entry.given, entry.clause, self.signoffs.submission_tasks
        if entry.kind in WORK and record.tasks:
            source = record.source_ref(clause)
            target, task = followups.task(record.ctx, source, clause, uow, task_id=given.get("task_id"),
                                          fields=given.get("task"))
            key = self.outcome_key(record, clause, entry.kind, uow)
            try:
                outcome = followups.outcome(target, source, {
                    **{name: given[name] for name in (*OUTCOME_FIELDS, "due") if name in given},
                    "outcome_key": given.get("outcome_key") or key, "evidence_key": key}, uow, blocker=given.get("blocker"))
            except DomainError as error:
                if error.code == "invalid_assignee":
                    raise ItemMissing("next_actor_id") from error
                raise
            if entry.kind == "track":
                record.track(clause, task["id"], outcome["id"], entry.mark)
                return
            waiting = entry.kind == "dependency"
            disposition = {"kind": "waiting" if waiting else "blocked", "outcome_id": outcome["id"], "definition": entry.mark,
                           **({"ref": given["ref"]} if waiting else {})}
        elif entry.kind == "dependency":
            disposition = {"kind": "waiting", "ref": given["ref"]}
        elif entry.kind == "result":
            # A self-reported result stays distinct from a server-verified effect.
            disposition = {"kind": "done", "evidence": given["evidence"],
                           **({"label": "worker_reported"} if entry.reported else {})}
        elif entry.kind == "answer" and "reply_id" not in given:
            disposition = {"kind": "answered", "pending_reply": self.named({
                "agent_id": record.written["agent_id"], "conversation_id": record.written["conversation_id"],
                "since": self.signoffs.clock()}, entry, uow)}
        elif entry.kind == "answer":
            ref = self.answered_on(given["reply_id"], uow)
            disposition = {"kind": "answered", **({"ref": ref} if ref else {}), "reply_id": given["reply_id"]}
        else:
            disposition = {"kind": "no_action", "reason": clause["text"][:2000]}
        if entry.kind in TOLD_KINDS and self.tells(record, uow):
            disposition["told"] = self.telling(record, entry, given.get("evidence"), uow)
        record.put({"clause_id": clause["id"], **disposition})

    @staticmethod
    def keep_rule(record, entry):
        if "rule" not in entry.given:
            return
        record.refresh()
        stored = next(found for found in record.dispositions if found["clause_id"] == entry.clause["id"])
        record.retell({**stored, "rule": entry.given["rule"]})

    def owner_words(self, ctx, record, uow):
        """What the owner typed here, not what they picked nor a draft they edited."""
        if isinstance(record, Message):
            return [self.owner_inputs.said(ctx, *record.source, uow) or ""]
        payload = record.judged["payload"]
        return [text for text in (payload.get("notes"), payload.get("feedback"),
                                  *(answer.get("notes") for answer in payload.get("answers") or ())) if text]

    @staticmethod
    def tells(record, uow):
        return record.tasks and intake.keeps_ledger(record.ctx, uow)

    def telling(self, record, entry, evidence, uow):
        """The ``told`` value; None while not told, with ``entry.not_told`` saying why a named reply does not count."""
        given = entry.given
        if "not_needed" in given:
            return {"not_needed": True}
        if "pending_reply" in given:
            return {"pending_reply": self.named({"agent_id": record.ctx.principal_id, "since": self.signoffs.clock()},
                                                entry, uow)}
        if "reply_id" not in given:
            return {"reply_id": evidence["id"]} if evidence and evidence["kind"] == "reply" else None
        rules = ClauseRules(self.signoffs, record.ctx, record.judged, uow, link_task=linked_task)
        entry.not_told = rules.told(given["reply_id"], evidence)
        return None if entry.not_told else {"reply_id": given["reply_id"]}

    def named(self, awaited, entry, uow):
        names = list(awaited.get("with", ()))
        for value in entry.given.get("same_reply", ()):
            event = inbox_event_id(uow.connection, value) if isinstance(value, str) else value
            if not isinstance(event, int):
                found = public_ids.resolve(uow.connection, value)
                names.append(found[1] if found else value)
                continue
            submission = uow.connection.execute("SELECT submission_id FROM signoff_submission_state WHERE event_id=?",
                                                (event,)).fetchone()
            row = uow.connection.execute("SELECT * FROM inbox_events WHERE id=?", (event,)).fetchone()
            if submission is not None:
                names.append(submission[0])
            elif row is not None:
                names.extend(note["id"] for note in (intake.owner_record(self.inbox, row, uow) or {}).get("notes", ()))
        return {**awaited, "with": sorted(set(names))} if names else awaited

    @staticmethod
    def only_adds(entry, stored):
        told = entry.kind in TOLD_KINDS and bool(set(TOLD) & set(entry.given))
        return (intake.EARLIER_ASKS[stored["kind"]] == entry.kind and (told or "rule" in entry.given)
                and set(entry.given) <= {"kind", "clause", "text", "rule", *(TELLING if told else ())})

    def retell(self, record, entry, stored, uow):
        if "pending_reply" in stored:  # an answer waiting for its reply
            if "same_reply" in entry.given:
                record.retell({**stored, "pending_reply": self.named(stored["pending_reply"], entry, uow)})
            return
        if entry.kind not in TOLD_KINDS or not self.tells(record, uow):
            return
        told = stored.get("told") or {}
        if "reply_id" in told or "not_needed" in told:
            return
        new = self.telling(record, entry, stored.get("evidence"), uow)
        if new and "pending_reply" in new and "pending_reply" in told:
            new = {"pending_reply": self.named(told["pending_reply"], entry, uow)}
        if new:
            record.retell({**stored, "told": new})

    @staticmethod
    def answered_on(reply_id, uow):
        row = uow.connection.execute(
            "SELECT 'task' AS type, item_id AS id FROM thread_messages WHERE id=:reply AND item_type='task' "
            "UNION ALL SELECT 'signoff', signoff_id FROM signoff_notes WHERE id=:reply "
            "UNION ALL SELECT 'signoff', id FROM signoffs WHERE id=:reply", {"reply": reply_id}).fetchone()
        return dict(row) if row else None

    @staticmethod
    def outcome_key(record, clause, kind, uow):
        """The item's stable key; a reopened clause recorded again takes the next number."""
        base = f"{record.source[0]}:{record.source[1]}:{clause_name(clause)[1:]}:{kind}"
        earlier = uow.connection.execute("SELECT count(*) FROM task_outcomes WHERE evidence_key=? OR evidence_key GLOB ?",
                                         (base, base + ":[0-9]*")).fetchone()[0]
        return f"{base}:{earlier + 1}" if earlier else base

    def offer(self, row, version, record, args, uow):
        receipt = self.receipt(record, uow)
        if receipt["event_state"] != "open" or receipt["remaining"]:
            return receipt
        named = {"source": args["source"]} if "source" in args else {"event_id": event_names(uow, [row["id"]])[row["id"]]}
        arguments = {**named, "items": [{"kind": "information", "text": "No ask in this message"}], "complete": True}
        if version is not None:
            arguments["expected_version"] = version
        return {**receipt, "next_action": {"tool": NAME, "arguments": arguments}}

    def receipt(self, record, uow, missing=(), conflicts=(), entries=()):
        found = record.found()
        saved, remaining, pending = [], [], []
        for clause in found["clauses"]:
            name, stored = clause_name(clause), found["dispositions"].get(clause["id"])
            if not intake.recorded(stored):
                remaining.append(name)
                if stored is not None and "pending_reply" in stored:
                    pending.append({"clause": name, "kind": "answer"})
                continue
            kind = intake.EARLIER_ASKS[stored["kind"]]
            shown = self.shown(record, stored, uow)
            saved.append({"clause": name, "kind": kind, **({"id": shown} if shown else {}),
                          "key": f"{record.source[0]}:{record.name}:{name[1:]}:{kind}"})
        return {"schema_version": SCHEMA_VERSION, "saved": saved, "remaining": remaining, "missing": list(missing),
                "conflicts": list(conflicts), **({"pending": pending} if pending else {}), "event_state": intake.status(found),
                **self.told_lines(record, found, entries, uow)}

    def told_lines(self, record, found, entries, uow):
        lines = {}
        names = [clause_name(clause) for clause in found["clauses"]
                 if pending_replies.untold(found["dispositions"].get(clause["id"]))]
        if names:
            why = "".join(f" {clause_name(entry.clause)}: {entry.not_told}." for entry in entries if entry.not_told)
            lines["untold"] = (f"{', '.join(names)}: the owner has not been told.{why} Send each again with reply_id, "
                               "pending_reply: true (tell him in this turn's reply) or not_needed: true.")
        waiting = pending_replies.waiting(uow, record.ctx.principal_id)
        if record.source in waiting and len(pending_replies.named_together(waiting)) < len(waiting):
            others = ", ".join(sorted(public_ids.public_for(uow.connection, source[1]) or source[1]
                                      for source in waiting if source != record.source))
            lines["also_pending"] = (f"This turn's reply is also awaited for {others}. If one reply covers them, send this "
                                     f"item again with same_reply: [{others}]; else it counts for none of them.")
        return lines

    @staticmethod
    def shown(record, stored, uow):
        evidence = stored.get("evidence")
        if evidence and evidence["kind"] == "receipt":
            return evidence["id"]
        link = record.binding(stored["clause_id"]) if stored["kind"] == "tracked" else None
        value = (link["outcome_id"] if link else stored.get("outcome_id") or (evidence or {}).get("id")
                 or stored.get("reply_id") or (stored.get("ref") or {}).get("id"))
        return value and (public_ids.public_for(uow.connection, value) or value)
