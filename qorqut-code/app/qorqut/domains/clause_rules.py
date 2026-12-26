"""When one ``inbox_resolve`` item is proven, answered or validly waiting. It only reads, and a record the caller may not
read answers as one that does not exist. The caller has translated public IDs into internal ones, except a receipt's."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, replace
from datetime import datetime
from types import SimpleNamespace

from qorqut_operations.actions.models import EVIDENCE_KEYS
from qorqut_operations.actions.operations import ActionOperations
from qorqut_operations.actions.scope import links as action_links, reader_scope, visible
from qorqut_operations.contracts import DomainError
from qorqut_operations.discussion.threads import read_attribution
from qorqut_operations.records import public_ids
from qorqut_operations.records.receipt_ids import resolve_receipt_id, signoff_complete
from qorqut_operations.signoffs.dependencies import REOPENED, end_of
from qorqut_operations.tasks import links as task_links
from qorqut_operations.tasks.lookup import TaskLookup
from qorqut_operations.tasks.models import normalize_snooze
from qorqut_operations.tasks.scope import global_tasks_allowed

from qorqut.composition.outbound_attempt_service import UNSETTLED
from qorqut.intake_contracts import ClauseVerdict
from qorqut.management.identity import configured_ordubashy, installation_owner

ACCEPTED = ClauseVerdict("accepted")
# The agent's own word for work that may have been done outside this program.
REPORTED = ClauseVerdict("accepted", reported=True)
REFUSED = task_links.HIDDEN | {"record_moved", "validation_error"}
CHAIN_LIMIT = 100
ENDED = ("ref names nothing that is still open: it must be a record you can read, not settled yet and not this request itself. "
         "A to-read card with the answer is no dependency: send it as kind answer, with its ID as reply_id.")
ANSWERS = ("Accepted as reply_id, each written by an agent after the request: a to-read card, a note on a card, or a Task "
           "comment with for_owner")
CHAT_ANSWERS = "; also your chat reply as reply:<id>, or pending_reply: true in the turn whose reply is the answer"


def missing(*fields, why="") -> ClauseVerdict:
    return ClauseVerdict("missing", tuple(fields), why)


def _older(at, bound):
    def moment(text):
        return datetime.fromisoformat(text.replace("Z", "+00:00"))
    return bound is not None and moment(at) < moment(bound)


def _allowed(read, *args):
    """What ``read`` returns, or None when it refuses the caller or finds nothing. Any other error is a real failure."""
    try:
        return read(*args)
    except DomainError as error:
        if error.code not in REFUSED:
            raise
        return None


def _internal(connection, identity):
    found = public_ids.resolve(connection, identity)
    return found[1] if found else identity


def _namespace(project_id):
    return f"project:{project_id}" if project_id else "global"


def _texts(value):
    """Every text inside a JSON value."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, (dict, list)):
        for part in value.values() if isinstance(value, dict) else value:
            yield from _texts(part)


@dataclass(frozen=True)
class _Input:
    """One owner input, from either record of it. ``signoff_id`` is the card of a submission."""

    source_kind: str
    source_id: str
    owner_id: str
    input_at: str
    project_id: str | None
    signoff_id: str | None
    dispositions: tuple


def _adapt(record, uow) -> _Input:
    """From what ``Submissions.view()`` returns or from an ``intake_ledger`` row."""
    if "source_kind" not in record:
        fields = ("signoff_submission", record["id"], record["principal_id"], record["created_at"],
                  record["proposal"]["review_project_id"], record["signoff_id"])
        entries = record["processing"]["dispositions"]
    else:
        kind, source_id, card, entries = record["source_kind"], record["source_id"], None, record.get("dispositions")
        if kind == "signoff_submission":  # the ledger keeps no dispositions of these: the submission's own state has them
            source_id = _internal(uow.connection, source_id)
            row = uow.connection.execute("SELECT s.signoff_id, t.dispositions_json FROM signoff_submissions s LEFT JOIN "
                                         "signoff_submission_state t ON t.submission_id=s.id WHERE s.id=?", (source_id,)).fetchone()
            if row is not None:
                card, entries = row["signoff_id"], json.loads(row["dispositions_json"] or "null")
        fields = (kind, source_id, record["owner_principal_id"], record["input_at"], record["project_id"], card)
    entries = entries.values() if isinstance(entries, dict) else entries or ()
    return _Input(*fields, tuple(entry for entry in entries if isinstance(entry, dict) and entry.get("kind") != REOPENED))


def _task_view(task) -> dict:
    # ``status`` of ``tasks_get`` reads needs_input while a Signoff is pending, even on a closed Task; ``work_status`` is stored.
    workers = task["worker_ids"] if "worker_ids" in task else task.get("worker_ids_json")
    return {"id": task["id"], "project_id": task["project_id"], "status": task.get("work_status") or task["status"],
            "archived": task.get("archived"), "worker_ids": tuple(workers or ())}


class _Reads:
    """One caller's authorized reads; each answers None (or False) for what the caller may not see. ``input`` is None for a
    caller that records a Task outcome."""

    def __init__(self, service, ctx, uow, source, link_task):
        self.service, self.app, self.ctx, self.uow, self.input, self.link_task = service, service.app, ctx, uow, source, link_task
        self.connection = uow.connection
        self.scope = (source or ctx).project_id

    def one(self, sql, *values):
        return self.connection.execute(sql, values).fetchone()

    def _authorize(self, refresh, project_id, operation):
        ctx = refresh(replace(self.ctx, project_id=project_id, review_project_id=project_id), self.uow)
        self.app.authorize(ctx, self.app.registry.get(operation), (), self.uow, namespace=_namespace(project_id))
        return ctx

    def scoped(self, project_id, operation):
        """The caller's context in that scope when it may run ``operation`` there."""
        return _allowed(self._authorize, self.app.current_context, project_id, operation)

    def task(self, task_id):
        """A Task the input may link to; without ``link_task`` one of the input's own scope."""
        if not task_id:
            return None
        if self.link_task is None:
            return self.task_in(self.scope, task_id)
        try:
            return _task_view(self.link_task(self.app, self.ctx, task_id, self.uow,
                                             submission_id=self.input and self.input.source_id).read(self.uow))
        except DomainError:  # any refusal, of whatever code, leaves the item unproven
            return None

    def task_in(self, project_id, task_id):
        def read():
            if project_id is None and not global_tasks_allowed(self.ctx, self.uow):
                return None
            return _task_view(task_links.resolve(SimpleNamespace(application=self.app), self.ctx,
                                                 {"project_id": project_id, "task_id": task_id}, self.uow))
        return _allowed(read)

    def outcome(self, outcome_id):
        row = self.one("SELECT * FROM task_outcomes WHERE id=?", outcome_id)
        return dict(row) if row is not None and self.task(row["task_id"]) is not None else None

    def signoff(self, signoff_id):
        head = self.one("SELECT review_project_id FROM signoffs WHERE id=?", signoff_id)
        return head and _allowed(lambda: self.service._row(
            self._authorize(self.service._context, head["review_project_id"], "signoffs_get"), signoff_id, self.uow))

    def action(self, action_id):
        row = ActionOperations.find(self.uow, action_id)
        if row is None:
            return None
        places = action_links(self.uow, action_id)
        for project_id in dict.fromkeys((None, self.ctx.project_id, *places)):
            ctx = self.scoped(project_id, "actions_get")
            if ctx is not None and _allowed(lambda: visible(reader_scope(ctx, self.uow), row, places)):
                return row
        return None

    def by_agent(self, principal_id, at):
        """Whether an agent wrote this, no earlier than the owner's input."""
        actor = self.uow.repository("principals").get(principal_id)
        return bool(actor) and actor["kind"] == "agent" and not _older(at, self.input and self.input.input_at)

    def in_person(self, kind, message_id, author):
        return read_attribution(self.uow, kind, message_id, author)["attribution"].get("kind") == "self"

    def own_cards(self):
        """The card the input came from: a submission's, or the one its note or private thread is on."""
        source = self.input
        if source.signoff_id:
            return {source.signoff_id}
        kind, _, identity = source.source_id.partition(":")
        sql = {"signoff-note": "SELECT signoff_id FROM signoff_notes WHERE id=?",
               "thread": "SELECT c.source_id FROM owner_conversation_messages m JOIN owner_conversations c "
                         "ON c.id=m.conversation_id WHERE m.id=? AND c.source_type='signoff'"}.get(kind)
        row = sql and self.one(sql, identity)
        return {row[0]} if row else set()


# Answers to the owner.


def answers(source_kind) -> str:
    return ANSWERS + (CHAT_ANSWERS if source_kind == "owner_chat" else "") + "."


def not_in_chat(source_kind) -> str:
    return f"pending_reply is only for what the owner wrote in your own chat. {answers(source_kind)}"


def _unanswered(reads, reply_id) -> str | None:
    """Why ``reply_id`` does not answer this input, or None when it does."""
    kind = reads.input.source_kind
    own = {"owner_thread": _thread_answer, "owner_note": _note_answer, "owner_chat": _chat_answer}.get(kind)
    why = None if own and own(reads, reply_id) else _linked_answer(reads, reply_id)
    return why and f"{why}. {answers(kind)}"


def _linked_answer(reads, reply_id):
    """Why ``reply_id`` is no to-read card, card note or Task comment for the owner that answers the input."""
    source = reads.input
    note = reads.one("SELECT signoff_id FROM signoff_notes WHERE id=?", reply_id)
    ref, project_id = {"type": "signoff", "id": note["signoff_id"] if note else reply_id}, source.project_id
    if reads.signoff(ref["id"]) is None:
        places = reads.connection.execute("SELECT project_id, item_id FROM thread_messages WHERE item_type='task' AND id=?",
                                          (reply_id,)).fetchall()
        task = next((task for place in places if (task := reads.task(place["item_id"])) and task["project_id"] == place["project_id"]), None)
        if task is None:
            return "reply_id names no card, card note or Task comment you can read"
        ref, project_id = {"type": "task", "id": task["id"]}, task["project_id"]
    own = reads.own_cards()
    submission = {"signoff_id": next(iter(own), None), "principal_id": source.owner_id, "created_at": source.input_at}
    try:
        reads.service.submissions.require_reply(replace(reads.ctx, project_id=project_id), submission,
                                                {"ref": ref, "reply_id": reply_id}, reads.uow)
    except DomainError:
        return ("reply_id is the request's own card" if reply_id in own
                else "reply_id is not an answer an agent gave the owner after the request")
    return None


def _named(identity, prefix):
    head, _, rest = identity.partition(":")
    return rest if head == prefix and rest else None


def _reads_owner_conversations(reads):
    return reads.ctx.principal_id in (configured_ordubashy(reads.uow), installation_owner(reads.uow))


def _written_at(reads, reply_id) -> str | None:
    """When ``reply_id``, a reply the owner can see, was written: a Chat reply of Ordubashy as ``reply:<id>``, or an answer
    ``_unanswered`` takes. ``None`` for anything else."""
    reply = _named(reply_id, "reply")
    if reply is not None and _reads_owner_conversations(reads):
        row = reads.one("SELECT completed_at FROM native_replies WHERE agent_id=? AND id=?", configured_ordubashy(reads.uow), reply)
        if row is not None:
            return row[0]
    if _unanswered(reads, reply_id):
        return None
    row = reads.connection.execute(" UNION ALL ".join(
        f"SELECT created_at FROM {table} WHERE id=:id" for table in ("owner_conversation_messages", "thread_messages",
        "signoff_notes", "signoffs", "focus_notes")), {"id": reply_id.removeprefix("thread:")}).fetchone()
    return row and row[0]


def _proof_time(reads, evidence) -> str | None:
    """When the proof of a result was recorded."""
    identity = evidence["id"]
    if evidence["kind"] == "receipt":
        found = resolve_receipt_id(reads.connection, reads.app.registry, identity)
        return found and found.saved_at
    if evidence["kind"] == "action":
        action = reads.action(identity)
        return action and action["created_at"]
    outcome = evidence["kind"] == "outcome" and reads.outcome(identity)
    row = outcome and reads.one("SELECT created_at FROM task_outcome_evidence WHERE id=?", outcome["evidence_id"])
    return row and row[0] or None


def _thread_answer(reads, reply_id):
    """Ordubashy's message in the ask's private conversation, by its bare id or as ``thread:<id>``."""
    ask = _named(reads.input.source_id, "thread")
    row = ask and _reads_owner_conversations(reads) and reads.one(
        "SELECT r.id, r.created_by, r.created_at FROM owner_conversation_messages a "
        "JOIN owner_conversations c ON c.id=a.conversation_id AND c.peer_agent_id IS NULL "
        "JOIN owner_conversation_messages r ON r.conversation_id=a.conversation_id "
        "WHERE a.id=? AND r.id=? AND r.author_role='coordinator'", ask, reply_id.removeprefix("thread:"))
    return (bool(row) and reads.by_agent(row["created_by"], row["created_at"])
            and reads.in_person("owner_conversation", row["id"], row["created_by"]))


def _note_answer(reads, reply_id):
    """An agent's comment on the record the owner's note is on."""
    kind, _, note = reads.input.source_id.partition(":")
    row = None
    if kind == "task-note":
        on = reads.one("SELECT project_id, item_type, item_id FROM thread_messages WHERE id=? AND item_type IN ('task','table')", note)
        if on and (reads.task_in(on["project_id"], on["item_id"]) if on["item_type"] == "task"
                   else reads.scoped(on["project_id"], "tables_get")) is not None:
            row = reads.one("SELECT recorder_id AS author, created_at FROM thread_messages WHERE project_id IS ? AND item_type=? "
                            "AND item_id=? AND id=? AND kind='comment' AND author_id=recorder_id "
                            "AND COALESCE(json_extract(attribution_json,'$.kind'),'self')='self'", *on, reply_id)
    elif kind == "signoff-note":
        on = reads.one("SELECT signoff_id FROM signoff_notes WHERE id=?", note)
        if on and reads.signoff(on["signoff_id"]) is not None:
            row = reads.one("SELECT created_by AS author, created_at FROM signoff_notes WHERE signoff_id=? AND id=?", *on, reply_id)
    elif kind == "focus-note":
        on = reads.one("SELECT card_id FROM focus_notes WHERE id=?", note)
        if on and reads.scoped(None, "focus_get") is not None:
            row = reads.one("SELECT created_by AS author, created_at FROM focus_notes WHERE card_id=? AND id=?", *on, reply_id)
    return (row is not None and reads.by_agent(row["author"], row["created_at"])
            and (kind != "signoff-note" or reads.in_person("signoff", reply_id, row["author"])))


def _chat_answer(reads, reply_id):
    """Ordubashy's ``reply:<id>`` in the owner's Chat with the agent the ask went to. Its native conversation does not matter:
    a restart or compaction starts a new one."""
    form, _, ask = reads.input.source_id.partition(":")
    asked = {"chat": "SELECT agent_id FROM native_owner_turns WHERE id=?",
             "message": "SELECT current_recipient_id FROM agent_messages WHERE id=?"}.get(form)
    reply = _named(reply_id, "reply")
    row = asked and reply and _reads_owner_conversations(reads) and reads.one(
        f"SELECT agent_id, completed_at FROM native_replies WHERE agent_id=({asked}) AND id=?", ask, reply)
    return (bool(row) and row["agent_id"] == configured_ordubashy(reads.uow)
            and reads.by_agent(row["agent_id"], row["completed_at"]))


# What a request is about.


# The owner's words of a message and the Task they were written on, by the form of its ID; a submission's has none. The text
# of a chat turn is only in the archive.
_MESSAGES = {
    "": "SELECT payload_json, NULL FROM signoff_submissions WHERE id=?",
    "task-note": "SELECT body, CASE item_type WHEN 'task' THEN item_id END FROM thread_messages WHERE id=?",
    "signoff-note": "SELECT body, NULL FROM signoff_notes WHERE id=?",
    "focus-note": "SELECT body, NULL FROM focus_notes WHERE id=?",
    "thread": "SELECT m.body, CASE c.source_type WHEN 'task' THEN c.source_id END FROM owner_conversation_messages m "
              "JOIN owner_conversations c ON c.id=m.conversation_id WHERE m.id=?",
    "message": "SELECT body, NULL FROM agent_messages WHERE id=?",
}
_WORDS = re.compile(r"[^\s<>()\[\]{}\"'`|,]+")


def _word(text):
    return text.rstrip(".:;!?/").casefold()


@dataclass(frozen=True)
class _Subject:
    """What proof must name to belong to a request: internal IDs, or a link, file or record its words or its card name."""

    cards: frozenset = frozenset()
    tasks: frozenset = frozenset()
    own: frozenset = frozenset()
    words: frozenset = frozenset()

    @property
    def records(self):
        return self.cards | self.tasks | self.own

    def named(self, connection, values) -> bool:
        for value in values:
            found = public_ids.resolve(connection, value)
            if (found[1] if found else value) in self.records:
                return True
            names = (value,) if "/" in value or "." in value else ()
            if found:
                names = found[1], public_ids.registered(connection, found[1]) or value
            if not self.words.isdisjoint(map(_word, names)):
                return True
        return False


def _subject(reads, task_id) -> _Subject:
    """Of the owner's input or, for a caller that has none, of the outcome's Task."""
    source, connection = reads.input, reads.connection
    if source is None:
        return _Subject(tasks=frozenset({task_id} - {None}))
    cards, tasks, texts = reads.own_cards(), set(), []
    for entry in source.dispositions:
        ref = entry.get("ref") or {}
        if entry.get("kind") == "tracked" and ref.get("type") == "task":
            tasks.add(ref["id"])
        if entry.get("outcome_id"):
            tasks.update(reads.one("SELECT task_id FROM task_outcomes WHERE id=?", entry["outcome_id"]) or ())
    for card in cards:
        tasks |= _card_tasks(connection, card)
        texts += _texts(json.loads(reads.one("SELECT preview_json FROM signoffs WHERE id=?", card)[0] or "null"))
    form, _, message = source.source_id.rpartition(":")
    row = form in _MESSAGES and reads.one(_MESSAGES[form], message)
    if row:
        texts += [row[0]] if form else _texts(json.loads(row[0]))
        tasks |= {row[1]} - {None}
    if source.source_kind == "signoff_submission":
        tasks.update(task for task, in connection.execute("SELECT task_id FROM signoff_submission_tasks WHERE submission_id=?",
                                                          (source.source_id,)))
    return _Subject(frozenset(cards), frozenset(tasks), frozenset({source.source_id, message}),
                    frozenset(_word(word) for text in texts for word in _WORDS.findall(text)))


def _card_tasks(connection, card):
    """The Tasks a card waits for, is about or reports on."""
    return {task for task, in connection.execute(
        "SELECT source_id FROM signoff_source_links WHERE signoff_id=? AND source_type='task' "
        "UNION SELECT task_id FROM signoff_report_tasks WHERE signoff_id=? "
        "UNION SELECT task_id FROM signoff_about_tasks WHERE signoff_id=?", (card, card, card))}


def _card_belongs(reads, subject, card):
    """Whether a card is the request's, is on one of its Tasks or proposes a change that names it."""
    return (card in subject.cards or not subject.tasks.isdisjoint(_card_tasks(reads.connection, card))
            or subject.named(reads.connection, _texts(json.loads(
                reads.one("SELECT change_set FROM signoffs WHERE id=?", card)[0])["arguments"])))


# Evidence. Each check answers None when it holds, a verdict of its own, or why the evidence proves nothing.


def check_evidence(service, ctx, evidence, uow, *, not_before=None, record=None, task=None, link_task=None) -> ClauseVerdict:
    """Whether ``evidence`` proves a result. A caller without the owner's ``record`` gives the outcome's ``task``."""
    source = None if record is None else _adapt(record, uow)
    return _proven(_Reads(service, ctx, uow, source, link_task), evidence, not_before, task)


def _proven(reads, evidence, not_before, task_id) -> ClauseVerdict:
    check = {"receipt": _receipt, "reply": _reply, "outcome": _outcome, "action": _action}[evidence.kind]
    found = check(reads, evidence.id, not_before, _subject(reads, task_id))
    if not isinstance(found, str):
        return ACCEPTED if found is None else found
    if reads.input is None:
        return missing("evidence", why=f"{found}.")
    name = next(iter(reads.own_cards()), reads.input.source_id)
    name = public_ids.registered(reads.connection, name) or name
    return missing("evidence", why=f"{found}. Accepted for any finished work: the action_id of an Action recorded after the "
                                   f"request with task_id (a Task of this request) or evidence.request {name}.")


def _receipt(reads, identity, not_before, subject):
    found = resolve_receipt_id(reads.connection, reads.app.registry, identity)
    if found is None:
        return "This is not the receipt ID of a saved change that can prove work"
    if not found.complete:
        return f"The change of this receipt is not finished ({found.state})"
    if _older(found.saved_at, not_before):
        return "This receipt is older than the request"
    if found.principal_id != reads.ctx.principal_id and not any(
            found.principal_id in task["worker_ids"] for task in map(reads.task, subject.tasks) if task):
        return "This receipt is of someone who is no Worker of a Task of this request"
    if (reads.input is not None and subject.records.isdisjoint(_texts(found.data))
            and (found.signoff_id is None or not _card_belongs(reads, subject, found.signoff_id))):
        return "This receipt is of a change to something other than the card or a Task of this request"
    return None


def _reply(reads, identity, not_before, subject):
    if reads.input is not None:
        why = _unanswered(reads, identity)
        return missing("evidence", why=why) if why else None
    for task in filter(None, map(reads.task, subject.tasks)):
        reply = reads.one(
            "SELECT created_at, recorder_id FROM thread_messages WHERE project_id IS ? AND item_type='task' AND item_id=? AND id=? "
            "AND kind='comment' AND json_extract(attribution_json,'$.audience')='owner' "
            "AND json_extract(attribution_json,'$.kind')='self'", task["project_id"], task["id"], identity)
        if reply and reads.by_agent(reply["recorder_id"], reply["created_at"]) and not _older(reply["created_at"], not_before):
            return None
    return "This is no comment of an agent to the owner on the Task"


def _outcome(reads, identity, not_before, subject):
    outcome = reads.outcome(identity)
    if outcome is None:
        return "No Task outcome you can read has this ID"
    proof = reads.one("SELECT label, created_at FROM task_outcome_evidence WHERE id=?", outcome["evidence_id"])
    if outcome["state"] != "satisfied" or proof is None or proof["label"] not in ("verified", "owner_confirmed"):
        return "This outcome is not verified and the owner did not confirm it"
    if _older(proof["created_at"], not_before):
        return "This outcome was settled before the request"
    asked_in = (outcome["source_ref"] or "").partition("#")[0].partition(":")[2]
    if reads.input is not None and outcome["task_id"] not in subject.tasks and asked_in not in subject.own:
        return "This outcome is on a Task that is not of this request"
    return None


def _action(reads, identity, not_before, subject):
    """An Action that belongs is the agent's report; one that also names a card that was applied is verified."""
    action, connection = reads.action(identity), reads.connection
    if action is None or action["withdrawn"]:
        return "No Action you can read has this ID"
    if _older(action["created_at"], not_before):
        return "This Action was recorded before the request"
    refs = action["refs_json"]
    card = reads.signoff(_internal(connection, refs.get("signoff")))  # stored as the recorder wrote it, so maybe a public ID
    applied = False
    if card is not None and card["id"] not in subject.cards:
        applied = card["state"] == "applied" and signoff_complete(connection, card["id"])
        if not applied and card["category"] != "input_request":
            return f"This Action names a Signoff whose change was not carried out ({card['state']})"
        if applied and (reads.input is None or _card_belongs(reads, subject, card["id"])):
            return None
    if subject.named(connection, [refs[key] for key in EVIDENCE_KEYS if refs.get(key)]):
        return None if applied else REPORTED
    return "This Action names neither the card, a Task, a link or file, nor the ID of this request"


# Waiting.


def _untracked(reads, item):
    """The fields a tracked, blocked or waiting item still lacks."""
    task = reads.task(item.task_id) if item.task_id is not None else None
    fields = [] if item.task_id is None or task and end_of("task", task) is None else ["task_id"]
    fields += [name for name in ("description", "evidence_requirement", "next_actor_id") if not getattr(item, name).strip()]
    try:
        checked = normalize_snooze(item.next_check_at, reads.service.clock())
    except DomainError:
        checked = None
    return fields if checked is not None else [*fields, "next_check_at"]


def _waits_on(reads, item) -> bool:
    """Whether ``item.ref`` names something readable and unresolved that is neither the input nor the item itself."""
    return {"signoff": _waits_on_signoff, "task": _waits_on_task, "outcome": _waits_on_outcome,
            "receipt": _waits_on_receipt, "calendar_event": _waits_on_event}[item.ref.type](reads, item)


def _waits_on_signoff(reads, item):
    """Judges the last card of the supersession chain, none of which may be the input's own."""
    own, identity, seen = reads.own_cards(), item.ref.id, set()
    while identity not in seen and len(seen) < CHAIN_LIMIT:
        seen.add(identity)
        card = reads.signoff(identity)
        if card is None or card["id"] in own:
            return False
        identity = card["superseded_by_id"]
        if not identity:
            return end_of("signoff", card) is None
    return False


def _own_task(reads, item):
    """The stored ID, whose case may differ from the one given."""
    return (reads.task(item.task_id) or {}).get("id")


def _waits_on_task(reads, item):
    task = reads.task(item.ref.id)
    return task is not None and task["id"] != _own_task(reads, item) and end_of("task", task) is None


def _waits_on_outcome(reads, item):
    outcome = reads.outcome(item.ref.id)
    return (outcome is not None and end_of("outcome", outcome) is None
            and (outcome["task_id"], outcome["outcome_key"]) != (_own_task(reads, item), item.outcome_key))


def _waits_on_receipt(reads, item):
    """An outbound attempt whose result is still open, by the ID its ``outcome_unknown`` refusal names."""
    row = reads.one("SELECT state, principal_id, task_id FROM outbound_attempts WHERE id=?", item.ref.id)
    return (row is not None and row["state"] in UNSETTLED
            and (row["principal_id"] == reads.ctx.principal_id or reads.task(row["task_id"]) is not None))


def _waits_on_event(reads, item):
    """An event ID that exactly one readable Task's event has. Whether the event has ended is not checked."""
    matches, lookup = 0, TaskLookup(SimpleNamespace(application=reads.app))
    for row in reads.connection.execute("SELECT task_id FROM calendar_event_tasks WHERE event_id=? "
                                        "ORDER BY connection_id, calendar_id", (item.ref.id,)).fetchall():
        task_id, places = lookup.find(reads.ctx, reads.uow, row["task_id"])
        matches += bool(places) and reads.task_in(places[0]["project_id"], task_id) is not None
    return matches == 1


class ClauseRules:
    """The ``ClauseRule`` of ``intake_contracts`` for the items of one owner input."""

    def __init__(self, service, ctx, record, uow, *, link_task=None):
        self.reads = _Reads(service, ctx, uow, _adapt(record, uow), link_task)

    def told(self, reply_id, evidence=None) -> str | None:
        """Why ``reply_id`` did not tell the owner of a result or blocker, or ``None`` when it did: a reply he can see,
        written after the proof of the result, or after his message when there is none."""
        written = _written_at(self.reads, reply_id)
        if written is None:
            return "reply_id names no reply the owner can see"
        since = evidence and _proof_time(self.reads, evidence) or self.reads.input.input_at
        return "reply_id was written before what it tells of" if _older(written, since) else None

    def waits_on(self, item) -> bool:
        """The rule for an agent that links no Task: ``item.ref`` alone."""
        return _waits_on(self.reads, item)

    def judge(self, item, context) -> ClauseVerdict:
        """``context`` is unused: every rule reads the records themselves."""
        reads, source = self.reads, self.reads.input
        if item.kind == "information":
            return ACCEPTED
        if item.kind == "result":
            return _proven(reads, item.evidence, source.input_at, None)
        if item.kind == "answer":
            if not item.pending_reply:
                why = _unanswered(reads, item.reply_id)
            else:  # an answer in this very turn of the chat, whose reply is not stored yet
                here = source.source_kind == "owner_chat" and reads.ctx.principal_id == configured_ordubashy(reads.uow)
                why = None if here else not_in_chat(source.source_kind)
            return missing("reply_id", why=why) if why else ACCEPTED
        fields, why = _untracked(reads, item), ""
        if item.kind == "blocker" and not item.blocker.strip():
            fields.append("blocker")
        if item.kind == "dependency" and not _waits_on(reads, item):
            fields.append("ref")
            why = ENDED
        return missing(*fields, why=why) if fields else ACCEPTED
