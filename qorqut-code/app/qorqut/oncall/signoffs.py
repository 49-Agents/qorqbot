"""``signoffs_open``, ``signoff_get``, ``signoff_prepare``, ``signoff_confirm`` and ``signoff_snooze``.

Nothing is decided without the owner's yes. ``signoff_prepare`` changes nothing: it returns the sentence to read back and
a one-use token bound to exactly what that sentence says. ``signoff_confirm`` acts only after a new owner message that was
not sent while a turn was running, and only while the Signoff is still what was read. The tokens live in this process, per
session, so they end with it. The decision itself is the ``runtime.signoffs`` method the dashboard's route calls. An
edit of a proposed action is ``amend``; approving it then decides exactly the revision the amendment returned. Snoozing
decides nothing, so it needs no read-back.
"""

from dataclasses import dataclass
import json
import logging
import secrets
import threading

from qorqut_operations import local_time
from qorqut_operations.contracts import DomainError, new_id, utc_now
from qorqut_operations.signoffs import questions
from qorqut_operations.signoffs.inputs import acknowledges, validate_response
from qorqut.transport.mcp import named_result

from .actions import action_log, ids_in, new_key
from .describe import about, about_signoffs, names_it
from .operations import owner_context, shown
from .ports import Tool

LOG = logging.getLogger(__name__)
DECISIONS = ("approve", "reject", "retry", "respond", "amend")
RESPONSE_FIELDS = ("selected_choices", "answers", "draft_values", "draft_answer", "talk_first")
NEXT_STEP = ("Say read_back to the owner. Call signoff_confirm with this token only after they answer it with a clear yes.")
READ_FIRST = ("read_back does not say what this approves: it names no person, words or thing. Read the card with "
              "signoff_get and tell the owner what it does before asking for the yes. ")
# What a yes came to, by the execution state the decision reports: the action usually runs just after the decision.
NOT_YET = ("Approved. It runs right after this and is not done yet: tell the owner it is approved and being done now, "
           "not that it is done.")
OUTCOMES = {
    "not_started": NOT_YET, "queued": NOT_YET, "dispatched": NOT_YET,
    "applied": "Approved, and it has been done.", "completed": "Approved, and it has been done.",
    "failed": "Approved, but it failed. signoff_get says why.",
    "conflicted": "It was not done: the Signoff is in conflict. signoff_get says why.",
    "canceled": "Approved, but it was canceled and was not done.",
    "reconciliation_required": "Approved, but it is not known whether it was done: it has to be checked.",
}


@dataclass(frozen=True)
class Prepared:
    signoff_id: str
    decision: str
    values: dict  # what the decision method is given besides the binding
    binding: tuple  # proposal revision, payload hash, status revision, draft revision
    after: int  # the newest owner message at the prepare
    read_back: str


def came_to(decision, after) -> dict:
    """In words what a yes to an action came to, for a result of ``signoff_confirm``."""
    said = OUTCOMES.get(after.get("execution_state")) if decision in ("approve", "retry") else None
    at = (after.get("preview") or {}).get("not_before")
    if said == NOT_YET and at and at > utc_now():
        said = f"Approved. It goes out {local_time.local(at):%A %Y-%m-%d at %H:%M}, not now."
    return {"message": said} if said else {}


def binding_of(signoff) -> tuple:
    return (signoff["proposal_revision"], signoff["payload_hash"], signoff["status_revision"],
            (signoff.get("draft_review") or {}).get("revision"))


def _quoted(text) -> str:
    return f"“{text}”"


def _spoken(value) -> str:
    """A new value of an edited field as the read-back says it."""
    if isinstance(value, bool):
        return "yes" if value else "no"
    return _quoted(value) if isinstance(value, str) else json.dumps(value)


def planned(signoff, decision, given) -> tuple[dict, str]:
    """What the decision method is to be given, and the one sentence that says all of it."""
    title = _quoted(signoff["title"])
    asks = signoff["category"] == "input_request"
    # An action's title is shared by many, so the sentence also says what it is about.
    subject = "" if asks else about(signoff.get("preview"), signoff.get("operation_name"))
    about_it = f": {subject}" if subject else ""
    sender = signoff.get("proposer_display_name") or "an agent"
    note = given.get("note")
    if note is not None and not isinstance(note, str):
        raise DomainError("validation_error", "note is text")
    note = note if note and note.strip() else None
    response = [name for name in RESPONSE_FIELDS if name in given]
    if decision != "respond" and response:
        raise DomainError("validation_error", f"{', '.join(response)} belongs to decision respond")
    if decision not in ("approve", "amend") and "changes" in given:
        raise DomainError("validation_error", "changes belongs to decision approve or amend")
    if decision == "retry":
        if note:
            raise DomainError("validation_error", "retry takes no note")
        if signoff["state"] != "failed":
            raise DomainError("invalid_transition", f"Only a failed action is retried; this one is {signoff['state']}")
        error = (signoff.get("error") or {}).get("message")
        return {}, f"Retry {title}, which failed" + (f" with {_quoted(error)}" if error else "") + about_it + "?"
    if not signoff.get("actionable"):
        raise DomainError("invalid_transition", f"This Signoff is {signoff['state']} and is not waiting for a decision")
    if decision in ("approve", "reject", "amend"):
        if decision != "reject" and asks:
            raise DomainError("invalid_transition", "This asks for an answer: use decision respond")
        if decision == "amend" or "changes" in given:
            return _edit(signoff, decision, f"{title} from {sender}{about_it}", note, given.get("changes"))
        if decision == "reject" and signoff.get("rejection_requires_message") and not note:
            raise DomainError("validation_error", "This rejection needs a reason: ask the owner for it and pass it as note")
        verb = "Approve" if decision == "approve" else "Reject"
        sentence = f"{verb} {title} from {sender}{about_it}" + (f", with the note {_quoted(note)}" if note else "") + "?"
        return ({"feedback": note} if note else {}), sentence
    if not asks:
        raise DomainError("invalid_transition", "This is an action: use decision approve or reject")
    form = signoff["input"]
    if given.get("talk_first"):
        if note or len(response) > 1:
            raise DomainError("validation_error", "talk_first sends nothing else")
        return {"talk_first": True}, f"Tell {sender} that you want to talk about {title} first?"
    if questions.is_questionnaire(form):
        return _answers(form, title, note, given)
    if "answers" in given:
        raise DomainError("validation_error", "answers is for a form with several questions")
    selected = given.get("selected_choices") or []
    values = {"notes": note or "", "selected_choices": selected}
    draft, answer = signoff.get("draft_review"), given.get("draft_answer")
    if draft is None and {"draft_values", "draft_answer"} & given.keys():
        raise DomainError("validation_error", "This is not a draft review")
    if draft is not None and answer not in ("approve", "reject"):
        raise DomainError("validation_error", "A draft review needs draft_answer: approve or reject")
    validate_response({**form, "selection_required": False} if answer == "reject" else form, values["notes"], selected)
    labels = [choice["label"] for choice in form["choices"] if choice["id"] in selected]
    said = ([f"the choice {', '.join(map(_quoted, labels))}"] if labels else []) + (
        [f"the words {_quoted(note)}"] if note else [])
    if draft is None:
        if acknowledges(form) and not said:
            return values, f"Mark {title} as read?"
        return values, f"Answer {title}" + (f" with {' and '.join(said)}" if said else "") + "?"
    current, changes = draft["values"], given.get("draft_values") or {}
    if not isinstance(changes, dict) or set(changes) - set(current):
        raise DomainError("validation_error", f"The draft's fields are: {', '.join(current)}")
    values |= {"draft_values": {**current, **changes}, "draft_answer": answer}
    labelled = {field["id"]: field["label"] for field in form["draft_fields"]}
    changed = [f"{labelled[name]} changed to {_quoted(value)}" for name, value in changes.items() if value != current[name]]
    said = (changed or ["the text unchanged"]) + said
    return values, f"{answer.capitalize()} the draft {title} with {' and '.join(said)}?"


def _edit(signoff, decision, named, note, changes) -> tuple[dict, str]:
    """The owner's edit of a proposed action, alone or with its approval."""
    editable = signoff.get("editable_fields") or []
    if not editable:
        raise DomainError("invalid_transition", "This action cannot be edited: approve or reject it as it is")
    if not isinstance(changes, dict) or not changes or set(changes) - set(editable):
        raise DomainError("validation_error", f"changes gives new values for: {', '.join(editable)}")
    said = " and ".join(f"the {name.replace('_', ' ')} changed to {_spoken(value)}" for name, value in changes.items())
    if decision == "amend":
        if note:
            raise DomainError("validation_error", "amend takes no note")
        return {"changes": changes}, f"Save {named}; with {said}, without approving it?"
    values = {"changes": changes, **({"feedback": note} if note else {})}
    return values, f"Approve {named}; with {said}" + (f", and the note {_quoted(note)}" if note else "") + "?"


def _answers(form, title, note, given) -> tuple[dict, str]:
    if {"selected_choices", "draft_values", "draft_answer"} & given.keys():
        raise DomainError("validation_error", "This form has several questions: pass answers")
    answers = given.get("answers")
    if isinstance(answers, list):
        answers = [{"selected_choices": [], "notes": "", **item} if isinstance(item, dict) else item for item in answers]
    checked = {item["question_id"]: item for item in questions.validate_answers(form, answers)}
    said = []
    for question in form["questions"]:
        answer = checked[question["id"]]
        words = [choice["label"] for choice in question["choices"] if choice["id"] in answer["selected_choices"]]
        words = ([", ".join(words)] if words else []) + ([_quoted(answer["notes"])] if answer["notes"].strip() else [])
        if not words:
            words = ["not now" if answer["status"] == "not_now" else "no answer"]
        said.append(f"{question['prompt']} — {' and '.join(words)}")
    values = {"answers": answers, **({"notes": note} if note else {})}
    comment = f"; and the comment {_quoted(note)}" if note else ""
    return values, f"Answer {title} with: {'; '.join(said)}{comment}?"


class Signoffs:
    def __init__(self, parts, gate):
        self.parts, self.gate = parts, gate
        self.log = action_log(parts)
        self.prepared: dict[str, dict[str, Prepared]] = {}  # session id -> token -> what was read back
        self.lock = threading.Lock()

    def read(self, context, signoff_id):
        result = self.parts.application.invoke(context, "signoffs_get", {"signoff_id": signoff_id})
        if result.status == "error":
            raise DomainError(result.error["code"], result.error["message"])
        return result

    def find(self, signoff_id):
        """The Signoff, and the context of the dashboard route that decides it: its project's, or Global."""
        context, _ = owner_context(self.parts)
        signoff = self.read(context, signoff_id).to_dict()["data"]["signoff"]
        if signoff["review_project_id"]:
            with self.parts.database.read() as uow:
                row = uow.connection.execute("SELECT slug FROM projects WHERE id=?",
                                             (signoff["review_project_id"],)).fetchone()
            context, _ = owner_context(self.parts, row[0])
        return context, signoff

    def open(self, session, arguments):
        context, _ = owner_context(self.parts)
        limit = arguments.get("limit", 30)
        query = {"scope": "global", "states": ["pending"], "limit": max(1, min(limit, 100)) if type(limit) is int else 30}
        if arguments.get("cursor"):
            query["cursor"] = arguments["cursor"]
        result = self.parts.application.invoke(context, "signoffs_list", query).to_dict()
        if result["status"] == "error":
            return result
        rows = result["data"]["items"]
        with self.parts.database.read() as uow:
            slugs = dict(uow.connection.execute("SELECT id, slug FROM projects").fetchall())
            subjects = about_signoffs(uow.connection, [row["id"] for row in rows])
        public = named_result(self.parts.database, "signoffs_list", result, new_id())["data"]["items"]
        items = []
        for row, item in zip(rows, public):
            if row.get("superseded_by_id"):
                continue
            form = row.get("input")
            kind = "action" if row["category"] != "input_request" else "report" if acknowledges(form) else "question"
            urgent = (row.get("attention") or {}).get("urgent")
            items.append({"id": item["id"], "title": row["title"], "kind": kind,
                          **({"about": subjects[row["id"]]} if subjects.get(row["id"]) else {}),
                          "from": row.get("proposer_display_name"), "created_at": row["created_at"],
                          **({"project": slugs.get(row["review_project_id"])} if row["review_project_id"] else {}),
                          **({"urgent": True} if urgent else {})})
        return {"open": items, "pending": result["data"]["counts"]["pending"],
                "next_cursor": result["data"]["next_cursor"]}

    def get(self, session, arguments):
        signoff_id = arguments.get("signoff_id")
        if not isinstance(signoff_id, str) or not signoff_id:
            raise DomainError("validation_error", "signoff_id is required")
        context, _ = owner_context(self.parts)
        return shown(self.parts, "signoffs_get", self.read(context, signoff_id).to_dict())

    def prepare(self, session, arguments):
        signoff_id, decision = arguments.get("signoff_id"), arguments.get("decision")
        if not isinstance(signoff_id, str) or not signoff_id:
            raise DomainError("validation_error", "signoff_id is required")
        if decision not in DECISIONS:
            raise DomainError("validation_error", "decision is approve, reject, retry, respond or amend")
        given = {name: arguments[name] for name in ("note", "changes", *RESPONSE_FIELDS)
                 if arguments.get(name) not in (None, False)}
        _, signoff = self.find(signoff_id)
        values, sentence = planned(signoff, decision, given)
        newest = self.gate.last_owner_message(session.id)
        token = secrets.token_urlsafe(9)
        prepared = Prepared(signoff["id"], decision, values, binding_of(signoff),
                            newest.sequence if newest else 0, sentence)
        with self.lock:
            # One session runs at a time, and only the latest read-back of a Signoff can be confirmed.
            held = {key: item for key, item in self.prepared.get(session.id, {}).items()
                    if item.signoff_id != prepared.signoff_id}
            self.prepared = {session.id: {**held, token: prepared}}
        self.gate.read_back(session.id, signoff["id"], signoff["title"], prepared.after)
        unclear = signoff["category"] != "input_request" and not names_it(signoff.get("preview"))
        return {"read_back": sentence, "token": token, "next": (READ_FIRST if unclear else "") + NEXT_STEP}

    def confirm(self, session, arguments):
        token = arguments.get("token")
        with self.gate.acting(session.id) as live:
            newest = self.gate.last_owner_message(live.id)
            with self.lock:
                prepared = self.prepared.get(live.id, {}).get(token)
                if prepared is None:
                    raise DomainError("not_found", "That confirmation is unknown, used or replaced: prepare the decision again")
                if not self.gate.stands(live.id, prepared.signoff_id):
                    raise DomainError("confirmation_required",
                                      "That read-back no longer counts: since then the owner spoke over a reply or went on "
                                      "speaking, or a note came in between. Prepare the decision again, read it to them and "
                                      "wait for their answer.")
                if newest is None or newest.sequence <= prepared.after or newest.during_turn:
                    raise DomainError("confirmation_required",
                                      "The owner has not answered this read-back. Read it to them again and wait for "
                                      f"their answer: {prepared.read_back}")
                del self.prepared[live.id][token]
            self.gate.forget_read_back(live.id, prepared.signoff_id)
            context, signoff = self.find(prepared.signoff_id)
            if binding_of(signoff) != prepared.binding:
                raise DomainError("stale_signoff", "This Signoff changed since it was read back: prepare the decision again")
            if "changes" in prepared.values:
                return self.edit(live, context, prepared, newest)
            value = self.logged(live, prepared, prepared.signoff_id, prepared.decision, newest,
                                lambda key: self.decide(context, prepared, key))
        if value["status"] == "error":
            return shown(self.parts, "signoffs_get", value)
        after = (value.get("data") or {}).get("signoff") or {}
        return {"status": value["status"], "decision": prepared.decision, "title": signoff["title"],
                "state": after.get("state"), "execution_state": after.get("execution_state"),
                **came_to(prepared.decision, after)}

    def logged(self, live, prepared, signoff_id, decision, words, act_with) -> dict:
        """One call of a decision method, between its two lines in the action log. ``act_with(key)`` makes it."""
        key = new_key(live)
        target = {"signoff_id": signoff_id, "decision": decision, "read_back": prepared.read_back}
        with self.log.act(live, "signoff_confirm", target, key, words) as act:
            value = act_with(key).to_dict()
            act.ids = ids_in(value.get("data"))
            if value["status"] == "error":
                act.error = value["error"]["code"]
        return value

    @staticmethod
    def bound(binding, key) -> dict:
        revision, payload_hash, status_revision = binding[:3]
        return {"proposal_revision": revision, "payload_hash": payload_hash,
                "expected_status_revision": status_revision, "idempotency_key": key}

    def decide(self, context, prepared, key):
        bound, service = self.bound(prepared.binding, key), self.parts.signoffs
        if prepared.decision == "respond":
            return service.respond(context, prepared.signoff_id, **bound, **prepared.values)
        if prepared.decision == "retry":
            return service.retry(context, prepared.signoff_id, **bound)
        return service.review(context, prepared.signoff_id, decision=prepared.decision, **bound, **prepared.values)

    def edit(self, live, context, prepared, words) -> dict:
        """Amend, then for ``approve`` approve exactly the revision the amendment returned."""
        values = dict(prepared.values)
        changes = values.pop("changes")
        service = self.parts.signoffs
        value = self.logged(live, prepared, prepared.signoff_id, "amend", words, lambda key: service.amend(
            context, prepared.signoff_id, changes=changes, **self.bound(prepared.binding, key)))
        if value["status"] == "error":
            return shown(self.parts, "signoffs_get", value)
        revised = value["data"]["signoff"]
        # The edit is a new Signoff that replaces the one read back.
        public = named_result(self.parts.database, "signoffs_get", value, new_id())["data"]["signoff"]["id"]
        saved = {"decision": prepared.decision, "title": revised["title"], "signoff_id": public}
        if prepared.decision == "amend":
            return {"status": "ok", **saved, "state": revised["state"],
                    "message": "The change is saved. The Signoff is still open: it is not approved."}
        try:
            approved = self.logged(live, prepared, revised["id"], "approve", words, lambda key: service.review(
                context, revised["id"], decision="approve", **self.bound(binding_of(revised), key), **values))
            failed = approved["error"] if approved["status"] == "error" else None
        except DomainError as error:
            failed = error.to_dict()
        except Exception:
            LOG.exception("The approval of an edited Signoff failed: %s", revised["id"])
            failed = {"code": "internal_error", "message": "The approval could not be made"}
        if failed:
            state = self.read(context, revised["id"]).to_dict()["data"]["signoff"]["state"]
            still = "is still open" if state == "pending" else f"is {state}"
            return {"status": "error", **saved, "state": state, "error": {"code": failed["code"], "message": (
                f"The change is saved, but the approval failed: {failed['message'].rstrip('.')}. "
                f"The Signoff {still} as {public}.")}}
        after = approved["data"]["signoff"]
        return {"status": approved["status"], **saved, "state": after["state"],
                "execution_state": after.get("execution_state"), **came_to(prepared.decision, after)}

    def snooze(self, session, arguments):
        signoff_id, until = arguments.get("signoff_id"), arguments.get("until")
        if not isinstance(signoff_id, str) or not signoff_id or not isinstance(until, str):
            raise DomainError("validation_error", "signoff_id and until are required")
        with self.gate.acting(session.id) as live:
            _, signoff = self.find(signoff_id)
            context, _ = owner_context(self.parts)  # the dashboard's snooze is not under a project
            target = {"signoff_id": signoff["id"], "until": until}
            with self.log.act(live, "signoff_snooze", target, None, self.gate.last_owner_message(live.id)):
                done = self.parts.signoffs.notifications.snooze(context, signoff["id"], until)
            self.gate.forget_read_back(live.id, signoff["id"])
        return {"snoozed": signoff["title"], "until": done["snoozed_until"]}


def tools(parts, gate) -> list:
    signoffs = Signoffs(parts, gate)
    text = {"type": "string"}
    return [
        Tool("signoffs_open", "List the Signoffs waiting for the owner, oldest first.",
             {"type": "object", "properties": {"limit": {"type": "integer", "minimum": 1, "maximum": 100},
                                               "cursor": text}},
             signoffs.open),
        Tool("signoff_get", "Read one Signoff in full.",
             {"type": "object", "required": ["signoff_id"], "properties": {"signoff_id": text}}, signoffs.get),
        Tool("signoff_prepare",
             "Step 1 of deciding a Signoff; changes nothing. Returns a sentence to read back to the owner and a token. "
             "approve or reject an action; amend to save an edit without approving; retry a failed one; respond to a "
             "question, report or draft review.",
             {"type": "object", "required": ["signoff_id", "decision"], "properties": {
                 "signoff_id": text,
                 "decision": {"type": "string", "enum": list(DECISIONS)},
                 "note": {"type": "string", "description": "The owner's words: feedback, a reason or a written answer"},
                 "changes": {"type": "object", "description": "approve or amend: new values for the Signoff's "
                                                              "editable_fields, only the ones to change"},
                 "selected_choices": {"type": "array", "items": text, "description": "respond: chosen choice ids"},
                 "answers": {"type": "array", "items": {"type": "object"},
                             "description": "respond to several questions: [{question_id, selected_choices, notes, not_now}]"},
                 "draft_answer": {"enum": ["approve", "reject"], "description": "respond to a draft review: required"},
                 "draft_values": {"type": "object", "description": "respond to a draft review: only the fields to change"},
                 "talk_first": {"type": "boolean", "description": "respond: the owner wants to talk before answering"}}},
             signoffs.prepare),
        Tool("signoff_confirm",
             "Step 2: carry out the prepared decision. Only after the owner answered the read-back with a clear yes.",
             {"type": "object", "required": ["token"], "properties": {"token": text}}, signoffs.confirm),
        Tool("signoff_snooze",
             "Put a waiting Signoff out of the owner's way until a time, at most 30 days ahead. It decides nothing.",
             {"type": "object", "required": ["signoff_id", "until"], "properties": {
                 "signoff_id": text,
                 "until": {"type": "string", "description": "ISO 8601 with its offset, like 2026-01-31T09:00:00-04:00"}}},
             signoffs.snooze)]
