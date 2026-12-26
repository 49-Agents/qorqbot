"""When one ``inbox_resolve`` item is proven, answered or validly waiting.

``ClauseRules`` is the ``ClauseRule`` of ``intake_contracts``; ``check_evidence`` is its evidence check for a caller that
has no owner input, such as ``tasks_update``. Both only read. An item that is not proven answers
``ClauseVerdict('missing', fields, why)`` with contract field names, and a record the caller may not read answers exactly
as one that does not exist. The caller translates public IDs into internal ones first; only a receipt keeps its public ID,
which the resolver takes.

What proves an owner's request belongs to it (``_Subject``). An Action that belongs counts as the agent's own report of
the work, which may have been done outside this program; one that also names a Signoff that was applied is verified. The
evidence of a Task outcome (no owner input) settles nothing by itself, so there only an Action has to name the Task.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime
import json
import re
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
REPORTED = ClauseVerdict("accepted", reported=True)
PROOF_LABELS = ("verified", "owner_confirmed")
# A read that refuses the caller, or finds nothing, leaves the item unproven. Any other error is a real failure.
REFUSED = task_links.HIDDEN | {"record_moved", "validation_error"}
CHAIN_LIMIT = 100


def missing(*fields, why="") -> ClauseVerdict:
    return ClauseVerdict("missing", tuple(fields), why)


def _moment(text):
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def _older(at, bound):
    return bound is not None and _moment(at) < _moment(bound)


# ----- the two record shapes -----------------------------------------------------------------------------------------


@dataclass(frozen=True)
class _Input:
    """What the rules need of an owner input, whichever of the two records it came from."""

    source_kind: str
    source_id: str
    owner_id: str
    input_at: str
    project_id: str | None
    signoff_id: str | None          # the Signoff of a submission
    dispositions: tuple


def _adapt(record, uow) -> _Input:
    """``record`` is what ``Submissions.view()`` returns, or an ``intake_ledger`` mapping."""
    if "source_kind" not in record:
        return _Input("signoff_submission", record["id"], record["principal_id"], record["created_at"],
                      record["proposal"]["review_project_id"], record["signoff_id"],
                      _entries(record["processing"]["dispositions"]))
    kind, source_id = record["source_kind"], record["source_id"]
    signoff_id, dispositions = None, record.get("dispositions")
    if kind == "signoff_submission":
        # The ledger keeps no dispositions for a submission: they are in the submission's own state.
        found = public_ids.resolve(uow.connection, source_id)
        source_id = found[1] if found else source_id
        row = uow.connection.execute("SELECT signoff_id FROM signoff_submissions WHERE id=?", (source_id,)).fetchone()
        if row is not None:
            signoff_id = row["signoff_id"]
            stored = uow.connection.execute("SELECT dispositions_json FROM signoff_submission_state WHERE submission_id=?",
                                            (source_id,)).fetchone()
            dispositions = json.loads(stored["dispositions_json"] or "null")
    return _Input(kind, source_id, record["owner_principal_id"], record["input_at"], record["project_id"], signoff_id,
                  _entries(dispositions))


def _entries(dispositions):
    values = dispositions.values() if isinstance(dispositions, dict) else dispositions or ()
    return tuple(entry for entry in values if isinstance(entry, dict) and entry.get("kind") != REOPENED)


def _task_view(task) -> dict:
    """One shape for a Task read: the raw row of ``tasks/links.resolve``, or the ``task`` of ``tasks_get``, which
    ``link_task`` returns. There ``status`` reads ``needs_input`` while a Signoff is pending, even on a closed Task, so
    ``work_status`` is the stored one where it is given."""
    workers = task.get("worker_ids") if "worker_ids" in task else task.get("worker_ids_json")
    return {"id": task["id"], "project_id": task["project_id"], "status": task.get("work_status") or task["status"],
            "archived": task.get("archived"), "worker_ids": tuple(workers or ())}


# ----- the authorized reads ------------------------------------------------------------------------------------------


class _Reads:
    """One caller's reads in one unit of work. Each answers ``None`` or ``False`` for what the caller may not see."""

    def __init__(self, service, ctx, uow, source, link_task):
        self.service, self.app, self.ctx, self.uow, self.input, self.link_task = service, service.app, ctx, uow, source, link_task
        self.connection = uow.connection
        self.scope = source.project_id if source else ctx.project_id

    def scoped(self, project_id, operation):
        """The caller's context in that scope when it may run ``operation`` there, else ``None``."""
        try:
            ctx = self.app.current_context(replace(self.ctx, project_id=project_id, review_project_id=project_id), self.uow)
            self.app.authorize(ctx, self.app.registry.get(operation), (), self.uow,
                               namespace="project:" + project_id if project_id else "global")
        except DomainError as error:
            if error.code not in REFUSED:
                raise
            return None
        return ctx

    def task(self, task_id):
        """The Task the input may link to; without ``link_task``, the Task of the input's own scope."""
        if not task_id:
            return None
        if self.link_task is not None:
            try:
                return _task_view(self.link_task(self.app, self.ctx, task_id, self.uow,
                                                 submission_id=self.input and self.input.source_id).read(self.uow))
            except DomainError:  # any refusal to link or read leaves the item unproven
                return None
        return self.task_in(self.scope, task_id)

    def task_in(self, project_id, task_id):
        try:
            if project_id is None and not global_tasks_allowed(self.ctx, self.uow):
                return None
            return _task_view(task_links.resolve(SimpleNamespace(application=self.app), self.ctx,
                                                 {"project_id": project_id, "task_id": task_id}, self.uow))
        except DomainError as error:
            if error.code not in REFUSED:
                raise
            return None

    def outcome(self, outcome_id):
        row = self.connection.execute("SELECT * FROM task_outcomes WHERE id=?", (outcome_id,)).fetchone()
        return None if row is None or self.task(row["task_id"]) is None else dict(row)

    def signoff(self, signoff_id):
        head = self.connection.execute("SELECT review_project_id FROM signoffs WHERE id=?", (signoff_id,)).fetchone()
        if head is None:
            return None
        try:
            project_id = head["review_project_id"]
            ctx = self.service._context(replace(self.ctx, project_id=project_id, review_project_id=project_id), self.uow)
            self.app.authorize(ctx, self.app.registry.get("signoffs_get"), (), self.uow,
                               namespace="project:" + project_id if project_id else "global")
            return self.service._row(ctx, signoff_id, self.uow)
        except DomainError as error:
            if error.code not in REFUSED:
                raise
            return None

    def action(self, action_id):
        row = ActionOperations.find(self.uow, action_id)
        if row is None:
            return None
        row_links = action_links(self.uow, action_id)
        for project_id in dict.fromkeys((None, self.ctx.project_id, *row_links)):
            ctx = self.scoped(project_id, "actions_get")
            if ctx is None:
                continue
            try:
                if visible(reader_scope(ctx, self.uow), row, row_links):
                    return row
            except DomainError as error:
                if error.code not in REFUSED:
                    raise
        return None

    def reads_owner_conversations(self):
        return self.ctx.principal_id in (configured_ordubashy(self.uow), installation_owner(self.uow))

    def by_agent(self, principal_id, at):
        """An agent's own words, no older than the owner's input."""
        actor = self.uow.repository("principals").get(principal_id)
        return bool(actor) and actor["kind"] == "agent" and not _older(at, self.input.input_at if self.input else None)

    def owner_comment(self, project_id, task_id, reply_id):
        """An owner-addressed Task comment its author wrote for themselves."""
        return self.connection.execute(
            "SELECT created_at, recorder_id FROM thread_messages WHERE project_id IS ? AND item_type='task' AND item_id=? "
            "AND id=? AND kind='comment' AND json_extract(attribution_json,'$.audience')='owner' "
            "AND json_extract(attribution_json,'$.kind')='self'", (project_id, task_id, reply_id)).fetchone()


# ----- answers -------------------------------------------------------------------------------------------------------


ANSWERS = ("Accepted as reply_id, each written by an agent after the request: a to-read card, a note on a card, or a Task "
           "comment with for_owner")
CHAT_ANSWERS = "; also your chat reply as reply:<id>, or pending_reply: true in the turn whose reply is the answer"


def _unanswered(reads, reply_id) -> str | None:
    """Why ``reply_id`` does not answer this input, or ``None`` when it does."""
    kind = reads.input.source_kind
    own = {"owner_thread": _thread_answer, "owner_note": _note_answer, "owner_chat": _chat_answer}.get(kind)
    if own is not None and own(reads, reply_id):
        return None
    why = _linked_answer(reads, reply_id)
    return why and f"{why}. {answers(kind)}"


def answers(source_kind) -> str:
    """What may answer an owner message of this kind."""
    return ANSWERS + (CHAT_ANSWERS if source_kind == "owner_chat" else "") + "."


def not_in_chat(source_kind) -> str:
    """Why ``pending_reply`` does not answer an owner message of this kind."""
    return f"pending_reply is only for what the owner wrote in your own chat. {answers(source_kind)}"


def _comment_task(reads, reply_id):
    """The readable Task whose discussion holds the comment ``reply_id``, or ``None``."""
    for row in reads.connection.execute("SELECT project_id, item_id FROM thread_messages WHERE item_type='task' AND id=?",
                                        (reply_id,)).fetchall():
        task = reads.task(row["item_id"])
        if task is not None and task["project_id"] == row["project_id"]:
            return task
    return None


def _linked_answer(reads, reply_id):
    """Why ``reply_id`` is no to-read card, card note or owner-addressed Task comment that answers the input, as
    ``require_reply`` judges it; ``None`` when it is one."""
    source = reads.input
    note = reads.connection.execute("SELECT signoff_id FROM signoff_notes WHERE id=?", (reply_id,)).fetchone()
    card = note["signoff_id"] if note else reply_id
    if reads.signoff(card) is not None:
        ref, project_id = {"type": "signoff", "id": card}, source.project_id
    else:
        task = _comment_task(reads, reply_id)
        if task is None:
            return "reply_id names no card, card note or Task comment you can read"
        ref, project_id = {"type": "task", "id": task["id"]}, task["project_id"]
    own = _source_signoffs(reads)
    submission = {"signoff_id": next(iter(own), None), "principal_id": source.owner_id, "created_at": source.input_at}
    try:
        reads.service.submissions.require_reply(replace(reads.ctx, project_id=project_id), submission,
                                                {"ref": ref, "reply_id": reply_id}, reads.uow)
    except DomainError:
        if reply_id in own:
            return "reply_id is the request's own card"
        return "reply_id is not an answer an agent gave the owner after the request"
    return None


def _thread_answer(reads, reply_id):
    """Ordubashy's message in the private conversation the ask was written in: ``thread:<id>`` as the history shows it, or the
    message ID its own write returned."""
    ask, reply = _named(reads.input.source_id, "thread"), reply_id.removeprefix("thread:")
    if ask is None or not reads.reads_owner_conversations():
        return False
    row = reads.connection.execute(
        "SELECT r.id, r.created_by, r.created_at FROM owner_conversation_messages a "
        "JOIN owner_conversations c ON c.id=a.conversation_id AND c.peer_agent_id IS NULL "
        "JOIN owner_conversation_messages r ON r.conversation_id=a.conversation_id "
        "WHERE a.id=? AND r.id=? AND r.author_role='coordinator'", (ask, reply)).fetchone()
    return (row is not None and reads.by_agent(row["created_by"], row["created_at"])
            and read_attribution(reads.uow, "owner_conversation", row["id"], row["created_by"])["attribution"].get("kind") == "self")


def _note_answer(reads, reply_id):
    """An agent's comment on the record the owner's note is on."""
    kind, _, note = reads.input.source_id.partition(":")
    connection = reads.connection
    if kind == "task-note":
        on = connection.execute("SELECT project_id, item_type, item_id FROM thread_messages WHERE id=? "
                                "AND item_type IN ('task','table')", (note,)).fetchone()
        if on is None:
            return False
        if on["item_type"] == "task":
            if reads.task_in(on["project_id"], on["item_id"]) is None:
                return False
        elif reads.scoped(on["project_id"], "tables_get") is None:
            return False
        row = connection.execute(
            "SELECT recorder_id, created_at FROM thread_messages WHERE project_id IS ? AND item_type=? AND item_id=? "
            "AND id=? AND kind='comment' AND author_id=recorder_id "
            "AND COALESCE(json_extract(attribution_json,'$.kind'),'self')='self'",
            (on["project_id"], on["item_type"], on["item_id"], reply_id)).fetchone()
        return row is not None and reads.by_agent(row["recorder_id"], row["created_at"])
    if kind == "signoff-note":
        on = connection.execute("SELECT signoff_id FROM signoff_notes WHERE id=?", (note,)).fetchone()
        if on is None or reads.signoff(on["signoff_id"]) is None:
            return False
        row = connection.execute("SELECT created_by, created_at FROM signoff_notes WHERE signoff_id=? AND id=?",
                                 (on["signoff_id"], reply_id)).fetchone()
        return (row is not None and reads.by_agent(row["created_by"], row["created_at"])
                and read_attribution(reads.uow, "signoff", reply_id, row["created_by"])["attribution"].get("kind") == "self")
    if kind == "focus-note":
        on = connection.execute("SELECT card_id FROM focus_notes WHERE id=?", (note,)).fetchone()
        if on is None or reads.scoped(None, "focus_get") is None:
            return False
        row = connection.execute("SELECT created_by, created_at FROM focus_notes WHERE card_id=? AND id=?",
                                 (on["card_id"], reply_id)).fetchone()
        return row is not None and reads.by_agent(row["created_by"], row["created_at"])
    return False


def _chat_answer(reads, reply_id):
    """Ordubashy's reply, ``reply:<id>``, in the owner's Chat with the agent the ask was sent to, in Chat (``chat:``) or as
    a message to its inbox (``message:``). The native conversation does not matter: a restart, /clear or compaction starts a
    new one."""
    form, _, ask = reads.input.source_id.partition(":")
    asked = {"chat": "SELECT agent_id FROM native_owner_turns WHERE id=?",
             "message": "SELECT current_recipient_id FROM agent_messages WHERE id=?"}.get(form)
    reply = _named(reply_id, "reply")
    if asked is None or reply is None or not reads.reads_owner_conversations():
        return False
    row = reads.connection.execute(
        f"SELECT agent_id, completed_at FROM native_replies WHERE agent_id=({asked}) AND id=?", (ask, reply)).fetchone()
    return (row is not None and row["agent_id"] == configured_ordubashy(reads.uow)
            and reads.by_agent(row["agent_id"], row["completed_at"]))


def _named(identity, prefix):
    head, _, rest = identity.partition(":")
    return rest if head == prefix and rest else None


def _written_at(reads, reply_id) -> str | None:
    """When ``reply_id``, a reply the owner can see, was written: a Chat reply of Ordubashy as ``reply:<id>``, or an answer
    ``_unanswered`` takes. ``None`` for anything else."""
    reply = _named(reply_id, "reply")
    if reply is not None and reads.reads_owner_conversations():
        row = reads.connection.execute("SELECT completed_at FROM native_replies WHERE agent_id=? AND id=?",
                                       (configured_ordubashy(reads.uow), reply)).fetchone()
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
    row = outcome and reads.connection.execute("SELECT created_at FROM task_outcome_evidence WHERE id=?",
                                               (outcome["evidence_id"],)).fetchone()
    return row and row[0] or None


# ----- what a request is about ---------------------------------------------------------------------------------------


# The owner's words of a message and the Task they were written on, by the form of its ID. A submission's ID has none, and
# the text of a chat turn is only in the archive.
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


@dataclass(frozen=True)
class _Subject:
    """What proof must name to belong to a request: its cards, its Tasks or its own ID, all as internal IDs, or a link, file
    or record that the card or the owner's words name."""

    cards: frozenset
    tasks: frozenset
    own: frozenset
    words: frozenset

    @property
    def records(self):
        return self.cards | self.tasks | self.own

    def named(self, connection, values) -> bool:
        """Whether one of these IDs and links is the request's."""
        for value in values:
            found = public_ids.resolve(connection, value)
            if (found[1] if found else value) in self.records:
                return True
            names = ((found[1], public_ids.registered(connection, found[1]) or value) if found
                     else (value,) if "/" in value or "." in value else ())
            if any(_word(name) in self.words for name in names):
                return True
        return False


def _word(text):
    """A word as two spellings of one link or ID are compared: without its closing punctuation and its case."""
    return text.rstrip(".:;!?/").casefold()


def _texts(value):
    """Every text inside a JSON value."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, (dict, list)):
        for part in value.values() if isinstance(value, dict) else value:
            yield from _texts(part)


def _subject(reads, task_id) -> _Subject:
    """The subject of the owner's input, or of ``task_id`` for a caller that has none."""
    if reads.input is None:
        return _Subject(frozenset(), frozenset({task_id} - {None}), frozenset(), frozenset())
    source, connection = reads.input, reads.connection
    cards, tasks, texts = _source_signoffs(reads), set(_linked_tasks(reads)), []
    for card in cards:
        tasks |= _card_tasks(connection, card)
        shown = connection.execute("SELECT preview_json FROM signoffs WHERE id=?", (card,)).fetchone()[0]
        texts += _texts(json.loads(shown or "null"))
    form, _, message = source.source_id.rpartition(":")
    row = connection.execute(_MESSAGES[form], (message,)).fetchone() if form in _MESSAGES else None
    if row is not None:
        texts += [row[0]] if form else _texts(json.loads(row[0]))
        tasks |= {row[1]} - {None}
    if source.source_kind == "signoff_submission":
        tasks.update(task for task, in connection.execute(
            "SELECT task_id FROM signoff_submission_tasks WHERE submission_id=?", (source.source_id,)))
    return _Subject(frozenset(cards), frozenset(tasks), frozenset({source.source_id, message}),
                    frozenset(_word(word) for text in texts for word in _WORDS.findall(text)))


def _card_tasks(connection, card):
    """The Tasks a card waits for, is about or reports on."""
    return {task for task, in connection.execute(
        "SELECT source_id FROM signoff_source_links WHERE signoff_id=? AND source_type='task' "
        "UNION SELECT task_id FROM signoff_report_tasks WHERE signoff_id=? "
        "UNION SELECT task_id FROM signoff_about_tasks WHERE signoff_id=?", (card, card, card))}


def _card_belongs(reads, subject, card):
    """Whether a card is the request's, is on one of its Tasks, or proposes a change that names it."""
    if card in subject.cards or _card_tasks(reads.connection, card) & subject.tasks:
        return True
    change = reads.connection.execute("SELECT change_set FROM signoffs WHERE id=?", (card,)).fetchone()[0]
    return subject.named(reads.connection, _texts(json.loads(change)["arguments"]))


# ----- evidence ------------------------------------------------------------------------------------------------------


def check_evidence(service, ctx, evidence, uow, *, not_before=None, record=None, task=None, link_task=None) -> ClauseVerdict:
    """Whether ``evidence`` (a kind and an ID) proves a result. ``task`` is the outcome's Task for a caller without a
    ``record``; ``not_before`` is the earliest moment the proof may date from."""
    reads = _Reads(service, ctx, uow, None if record is None else _adapt(record, uow), link_task)
    return _proven(reads, evidence, not_before, task)


def _proven(reads, evidence, not_before, task_id) -> ClauseVerdict:
    proof = {"receipt": _receipt, "reply": _reply, "outcome": _outcome, "action": _action}[evidence.kind]
    return proof(reads, evidence.id, not_before, _subject(reads, task_id))


def _unproven(reads, why) -> ClauseVerdict:
    """Refused, with the proof that work of any kind can have."""
    if reads.input is None:
        return missing("evidence", why=f"{why}.")
    name = next(iter(_source_signoffs(reads)), reads.input.source_id)
    name = public_ids.registered(reads.connection, name) or name
    return missing("evidence", why=f"{why}. Accepted for any finished work: the action_id of an Action recorded after the "
                                   f"request with task_id (a Task of this request) or evidence.request {name}.")


def _receipt(reads, identity, not_before, subject):
    found = resolve_receipt_id(reads.connection, reads.app.registry, identity)
    if found is None:
        return _unproven(reads, "This is not the receipt ID of a saved change that can prove work")
    if not found.complete:
        return _unproven(reads, f"The change of this receipt is not finished ({found.state})")
    if _older(found.saved_at, not_before):
        return _unproven(reads, "This receipt is older than the request")
    if found.principal_id != reads.ctx.principal_id and not any(
            found.principal_id in task["worker_ids"] for task in map(reads.task, subject.tasks) if task is not None):
        return _unproven(reads, "This receipt is of someone who is no Worker of a Task of this request")
    if reads.input is None or not subject.records.isdisjoint(_texts(found.data)) or (
            found.signoff_id is not None and _card_belongs(reads, subject, found.signoff_id)):
        return ACCEPTED
    return _unproven(reads, "This receipt is of a change to something other than the card or a Task of this request")


def _linked_tasks(reads):
    """The tracked Tasks and the Task of each outcome the input's dispositions name."""
    tasks = []
    for entry in reads.input.dispositions:
        ref = entry.get("ref") or {}
        if entry.get("kind") == "tracked" and ref.get("type") == "task":
            tasks.append(ref["id"])
        if entry.get("outcome_id"):
            row = reads.connection.execute("SELECT task_id FROM task_outcomes WHERE id=?", (entry["outcome_id"],)).fetchone()
            if row is not None:
                tasks.append(row["task_id"])
    return list(dict.fromkeys(tasks))


def _reply(reads, identity, not_before, subject):
    if reads.input is not None:
        why = _unanswered(reads, identity)
        return missing("evidence", why=why) if why else ACCEPTED
    for task in filter(None, map(reads.task, subject.tasks)):
        reply = reads.owner_comment(task["project_id"], task["id"], identity)
        if reply is not None and reads.by_agent(reply["recorder_id"], reply["created_at"]) and not _older(reply["created_at"], not_before):
            return ACCEPTED
    return _unproven(reads, "This is no comment of an agent to the owner on the Task")


def _outcome(reads, identity, not_before, subject):
    outcome = reads.outcome(identity)
    if outcome is None:
        return _unproven(reads, "No Task outcome you can read has this ID")
    row = reads.connection.execute("SELECT label, created_at FROM task_outcome_evidence WHERE id=?", (outcome["evidence_id"],)).fetchone()
    if outcome["state"] != "satisfied" or row is None or row["label"] not in PROOF_LABELS:
        return _unproven(reads, "This outcome is not verified and the owner did not confirm it")
    if _older(row["created_at"], not_before):
        return _unproven(reads, "This outcome was settled before the request")
    asked_in = (outcome["source_ref"] or "").partition("#")[0].partition(":")[2]
    if reads.input is None or outcome["task_id"] in subject.tasks or asked_in in subject.own:
        return ACCEPTED
    return _unproven(reads, "This outcome is on a Task that is not of this request")


def _action(reads, identity, not_before, subject):
    action = reads.action(identity)
    if action is None or action["withdrawn"]:
        return _unproven(reads, "No Action you can read has this ID")
    if _older(action["created_at"], not_before):
        return _unproven(reads, "This Action was recorded before the request")
    refs = action["refs_json"]
    # An Action's refs are stored as the recorder wrote them, so the Signoff may be named by its public ID.
    found = public_ids.resolve(reads.connection, refs.get("signoff"))
    card = reads.signoff(found[1] if found else refs.get("signoff"))
    applied = card is not None and card["state"] == "applied" and signoff_complete(reads.connection, card["id"])
    if card is not None and card["id"] not in subject.cards:
        if not applied and card["category"] != "input_request":
            return _unproven(reads, f"This Action names a Signoff whose change was not carried out ({card['state']})")
        if applied and (reads.input is None or _card_belongs(reads, subject, card["id"])):
            return ACCEPTED
    if subject.named(reads.connection, [refs[key] for key in EVIDENCE_KEYS if refs.get(key)]):
        return ACCEPTED if applied and card["id"] not in subject.cards else REPORTED
    return _unproven(reads, "This Action names neither the card, a Task, a link or file, nor the ID of this request")


# ----- waiting -------------------------------------------------------------------------------------------------------


ENDED = ("ref names nothing that is still open: it must be a record you can read, not settled yet and not this request itself. "
         "A to-read card with the answer is no dependency: send it as kind answer, with its ID as reply_id.")


def _untracked(reads, item):
    """The fields a tracked, blocked or waiting item still lacks."""
    fields = []
    if item.task_id is not None:
        task = reads.task(item.task_id)
        if task is None or end_of("task", task) is not None:
            fields.append("task_id")
    fields.extend(name for name in ("description", "evidence_requirement", "next_actor_id")
                  if not getattr(item, name).strip())
    try:
        if normalize_snooze(item.next_check_at, reads.service.clock()) is None:
            fields.append("next_check_at")
    except DomainError:
        fields.append("next_check_at")
    return fields


def _waits_on(reads, item) -> bool:
    """Whether ``item.ref`` names something readable, distinct from the input and the item, and still unresolved."""
    check = {"signoff": _waits_on_signoff, "task": _waits_on_task, "outcome": _waits_on_outcome,
             "receipt": _waits_on_receipt, "calendar_event": _waits_on_event}[item.ref.type]
    return check(reads, item)


def _waits_on_signoff(reads, item):
    """The last Signoff of the supersession chain is judged; no Signoff of the chain may be the input's own."""
    own, identity, seen = _source_signoffs(reads), item.ref.id, set()
    while identity not in seen and len(seen) < CHAIN_LIMIT:
        seen.add(identity)
        row = reads.signoff(identity)
        if row is None or row["id"] in own:
            return False
        if not row["superseded_by_id"]:
            return end_of("signoff", row) is None
        identity = row["superseded_by_id"]
    return False


def _source_signoffs(reads):
    """The Signoff this input came from, when it came from one: a submission's card, or the card a note or thread is on."""
    source = reads.input
    if source.signoff_id:
        return {source.signoff_id}
    kind, _, identity = source.source_id.partition(":")
    queries = {"signoff-note": "SELECT signoff_id FROM signoff_notes WHERE id=?",
               "thread": "SELECT c.source_id FROM owner_conversation_messages m JOIN owner_conversations c "
                         "ON c.id=m.conversation_id WHERE m.id=? AND c.source_type='signoff'"}
    row = reads.connection.execute(queries[kind], (identity,)).fetchone() if kind in queries else None
    return {row[0]} if row else set()


def _own_task(reads, item):
    """The ID of the item's Task as it is stored, which may differ in case from the one given."""
    task = reads.task(item.task_id)
    return None if task is None else task["id"]


def _waits_on_task(reads, item):
    task = reads.task(item.ref.id)
    return task is not None and task["id"] != _own_task(reads, item) and end_of("task", task) is None


def _waits_on_outcome(reads, item):
    outcome = reads.outcome(item.ref.id)
    if outcome is None or end_of("outcome", outcome) is not None:
        return False
    return not (outcome["task_id"] == _own_task(reads, item) and outcome["outcome_key"] == item.outcome_key)


def _waits_on_receipt(reads, item):
    """A provider receipt that was lost: the outbound attempt by the ID its ``outcome_unknown`` refusal names, while its
    result is open. The caller made the attempt, or may read its Task."""
    row = reads.connection.execute("SELECT state, principal_id, task_id FROM outbound_attempts WHERE id=?",
                                   (item.ref.id,)).fetchone()
    return (row is not None and row["state"] in UNSETTLED
            and (row["principal_id"] == reads.ctx.principal_id or reads.task(row["task_id"]) is not None))


def _waits_on_event(reads, item):
    """A bare event ID: accepted when exactly one event of that ID has a Task the caller may read. Whether the event has
    ended is not checked."""
    return len(_event_matches(reads, item.ref.id)) == 1


def _event_matches(reads, event_id):
    """The ``(connection_id, calendar_id)`` of each event with this ID whose Task the caller may read."""
    matches = []
    for row in reads.connection.execute("SELECT connection_id, calendar_id, task_id FROM calendar_event_tasks "
                                        "WHERE event_id=? ORDER BY connection_id, calendar_id", (event_id,)).fetchall():
        lookup = TaskLookup(SimpleNamespace(application=reads.app))
        task_id, places = lookup.find(reads.ctx, reads.uow, row["task_id"])
        if places and reads.task_in(places[0]["project_id"], task_id) is not None:
            matches.append((row["connection_id"], row["calendar_id"]))
    return matches


# ----- the rules -----------------------------------------------------------------------------------------------------


class ClauseRules:
    """The per-clause rules for the items of one owner input."""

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
        """Whether ``item.ref`` alone is a valid thing to wait on: the rule for an agent that links no Task."""
        return _waits_on(self.reads, item)

    def judge(self, item, context) -> ClauseVerdict:
        """``context`` is the detail read the contract passes; every rule reads the records themselves."""
        reads = self.reads
        if item.kind == "information":
            return ACCEPTED
        if item.kind == "result":
            return _proven(reads, item.evidence, reads.input.input_at, None)
        if item.kind == "answer":
            if item.pending_reply:
                # A same-turn answer in direct chat, before its reply row exists.
                current = (reads.input.source_kind == "owner_chat"
                           and reads.ctx.principal_id == configured_ordubashy(reads.uow))
                return ACCEPTED if current else missing("reply_id", why=not_in_chat(reads.input.source_kind))
            why = _unanswered(reads, item.reply_id)
            return missing("reply_id", why=why) if why else ACCEPTED
        fields = _untracked(reads, item)
        if item.kind == "blocker" and not item.blocker.strip():
            fields.append("blocker")
        why = ""
        if item.kind == "dependency" and not _waits_on(reads, item):
            fields.append("ref")
            why = ENDED
        return missing(*fields, why=why) if fields else ACCEPTED


__all__ = ["ENDED", "ClauseRules", "check_evidence", "not_in_chat"]
