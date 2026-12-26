"""Typed, versioned contracts for the inbox intake.

One module, no runtime wiring: nothing here registers a tool or touches storage. It fixes the shapes of
``inbox_resolve``, ``inbox_list``, the shared receipt, the Watcher opening and report, and the interface by which
per-clause rules judge an item.

Sources:

- ``qorqut-operations/qorqut_operations/application/plans.py`` holds the JSON-schema vocabulary reused below: the public
  ID pattern (``records/public_ids.py``), ``IDENTITY`` (1..200), ``TEXT`` (1..2000), ``DATE`` and the closed-object
  style (``additionalProperties`` false, which pydantic spells ``extra='forbid'``).
- ``qorqut-operations/qorqut_operations/signoffs/submissions.py:117-145`` holds the disposition, reference and reply
  vocabularies; ``tasks/outcomes.py`` the outcome fields ``tasks_outcome_add`` requires; ``inbox/service.py`` and
  ``watcher/operations.py`` today's row and opening shapes.

The module lives in the app because pydantic 2.13 is an app dependency only (``app/pyproject.toml:17``);
``qorqut-operations/contracts.py`` is deliberately stdlib-only. ``SCHEMA_VERSION`` is the version existing payloads
already carry (``submission_schema_version`` in ``inbox/service.py``).

Placement and versions:

- All four source kinds are first-class. A chat, thread or note ask is referenced only by
  the ``id`` that ``conversation_history_search`` and ``conversation_history_get`` return, as-is; no private text is
  copied into the intake queue, and recording an ask from any channel grants no authority to act.
- ``expected_version`` is refused with ``source``: owner messages are immutable, so a request that carries a source has
  no version to fence. With ``event_id`` it stays optional in the schema, because whether the event shows a
  ``source_version`` is a property of the stored row: ``inbox_events.source_revision`` is nullable
  (``inbox/history.py:37``) and events inserted as direct messages or by dispatch carry none. The server requires it
  whenever the row shows a version and refuses a stale write with ``StaleVersion``. The half a schema can
  carry is exported: ``inbox_resolve_request`` forbids ``expected_version`` beside ``source``.
- ``schema_version`` sits on both requests, both receipt variants and the Watcher report. The two
  detail payloads carry none: the request that asks for the read carries the version, and each list row carries its own.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Annotated, Any, Final, Literal, Protocol, Union
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

SCHEMA_VERSION: Final[int] = 2
# Version 2 only adds to version 1. A request may still carry 1.
ACCEPTED_VERSIONS: Final[tuple[int, ...]] = (1, 2)

# The public short ID is six characters of the 33-character alphabet (``records/public_ids.py:33-34``); a write also
# accepts the internal integer, written as digits without a sign or a leading zero.
PUBLIC_ID_PATTERN: Final[str] = r"^[2-9a-hj-km-np-zA-HJ-KM-NP-Z]{6}$"
EVENT_ID_PATTERN: Final[str] = rf"{PUBLIC_ID_PATTERN}|^[1-9][0-9]*$"
# The model names a persisted clause as ``cN``; the server composes the full stable key.
CLAUSE_PATTERN: Final[str] = r"^c[1-9][0-9]*$"

SOURCE_KINDS: Final[tuple[str, ...]] = ("signoff_submission", "owner_note", "owner_thread", "owner_chat")
ITEM_KINDS: Final[tuple[str, ...]] = ("result", "answer", "track", "dependency", "blocker", "information")
EVENT_STATES: Final[tuple[str, ...]] = ("open", "partial", "handled", "needs_attention", "blocked")
ROW_STATUSES: Final[tuple[str, ...]] = (*EVENT_STATES, "unavailable")
# The row ``kind`` adds ``notification`` for an event with no owner input (agent message, dispatch, Watcher report); it is
# a row value only. The resolve request's ``source`` union stays at the four owner kinds.
ROW_KINDS: Final[tuple[str, ...]] = (*SOURCE_KINDS, "notification")
RUN_STATES: Final[tuple[str, ...]] = ("queued", "running", "done", "abandoned")
STALE_CAUSES: Final[tuple[str, ...]] = ("stale_submission_claim", "revision_conflict", "stale_signoff")
EVIDENCE_KINDS: Final[tuple[str, ...]] = ("action", "reply", "receipt", "outcome")
REF_TYPES: Final[tuple[str, ...]] = ("signoff", "task", "outcome", "calendar_event", "receipt")
REPORT_KINDS: Final[tuple[str, ...]] = ("unrecorded_ask", "stalled_work", "someone_waiting")
# Why the Watcher's promise read lists a promise: every listed one went wrong.
PROMISE_REASONS: Final[tuple[str, ...]] = ("no_disposition", "closed_without_proof", "target_gone",
                                           "unsettled_on_closed_task")

PublicId = Annotated[str, Field(pattern=PUBLIC_ID_PATTERN, description="The six-character public short ID.")]
EventId = Annotated[str, Field(pattern=EVENT_ID_PATTERN, description="A public short ID or the internal integer as digits.")]
ClauseName = Annotated[str, Field(pattern=CLAUSE_PATTERN, description="An event-scoped clause name, c1..cN.")]
# Each closed vocabulary is written once, above, and unpacked here, so a corrected value is one edit in one place.
ItemKind = Literal[*ITEM_KINDS]
RowKind = Literal[*ROW_KINDS]
EventState = Literal[*EVENT_STATES]
RowStatus = Literal[*ROW_STATUSES]
RunState = Literal[*RUN_STATES]
StaleCause = Literal[*STALE_CAUSES]
EvidenceKind = Literal[*EVIDENCE_KINDS]
RefType = Literal[*REF_TYPES]
ReportKind = Literal[*REPORT_KINDS]
PromiseReason = Literal[*PROMISE_REASONS]
RequestVersion = Literal[*ACCEPTED_VERSIONS]
Identity = Annotated[str, Field(min_length=1, max_length=200)]
Text = Annotated[str, Field(min_length=1, max_length=2000)]
When = Annotated[str, Field(max_length=64, description="A time the host's date reader accepts, as tasks_next_check_at does.")]
Key = Annotated[str, Field(
    # source_id may contain colons: the IDs conversation_history_search/get return are a prefix and a row ID joined by
    # one, as in chat:42, thread:42, task-note:42 and signoff-note:42. Only whitespace is refused. The key stays
    # parseable from the right: the ordinal is digits and the item kind is a closed vocabulary, so an all-digit last
    # segment is the optional n.
    pattern=rf"^(signoff_submission|owner_note|owner_thread|owner_chat):[^\s]+:[1-9][0-9]*:"
            rf"(result|answer|track|dependency|blocker|information)(:[1-9][0-9]*)?$",
    description="The full stable key <source_kind>:<source_id>:<clause_ordinal>:<item_kind>[:<n>]; "
                "source_id may contain colons and is read from the right.")]
OutcomeKey = Annotated[str, Field(min_length=1, max_length=200)]


class Contract(BaseModel):
    """Closed object, as ``plans.schema`` builds them: an unknown field is refused, never carried along."""

    model_config = ConfigDict(extra="forbid")


# ----- the typed source ------------------------------------------------------------------------------------------------


class SignoffSubmissionSource(Contract):
    """A Signoff submission's public short ID."""

    kind: Literal["signoff_submission"]
    id: Identity


class OwnerNoteSource(Contract):
    """An owner note, referenced only by the ID ``conversation_history_search`` returns, as-is."""

    kind: Literal["owner_note"]
    id: Identity


class OwnerThreadSource(Contract):
    """An owner thread, referenced only by the ID ``conversation_history_search`` returns, as-is."""

    kind: Literal["owner_thread"]
    id: Identity


class OwnerChatSource(Contract):
    """An owner chat, referenced only by the ID ``conversation_history_search`` returns, as-is."""

    kind: Literal["owner_chat"]
    id: Identity


Source = Annotated[Union[SignoffSubmissionSource, OwnerNoteSource, OwnerThreadSource, OwnerChatSource],
                   Field(discriminator="kind")]


# ----- shared references --------------------------------------------------------------------------------------------


class Evidence(Contract):
    """What proves a result: an action, reply, receipt or verified Task outcome, by the ID a read shows."""

    kind: EvidenceKind
    id: Identity


class Ref(Contract):
    """A typed link: the disposition ref's shape, with the further kinds an intake item can wait on."""

    type: RefType
    id: Identity


# ----- the clause rule interface (interface only, no rules) ---------------------------------------------------------


@dataclass(frozen=True)
class ClauseVerdict:
    """One clause rule's answer for one item: accepted, or missing with the reasons a client can act on.

    ``why`` says in words which condition failed and what would be accepted. ``reported`` marks accepted evidence that is
    the agent's own report of the work, not an effect the server can verify."""

    status: Literal["accepted", "missing"]
    reasons: tuple[str, ...] = ()
    why: str = ""
    reported: bool = False


class ClauseRule(Protocol):
    """How ``inbox_resolve`` asks the per-clause rules about one item.

    ``context`` is the detail read (``InboxDetail``), so a rule sees exactly what the caller's authorized read showed,
    never more. The contract fixes the signature only; the rules live in ``domains/clause_rules.py``.
    """

    def judge(self, item: Any, context: Any) -> ClauseVerdict:
        """Return the verdict for ``item`` under ``context``."""


# ----- items ----------------------------------------------------------------------------------------------------------

# The clause wording an item starts its clause with: 1..200 in ``inbox_resolve`` (stored whole), while the old
# ``signoffs_submission_resolve`` keeps its 1..8000 bound. Both are one constant each, so a later correction is one line.
CLAUSE_TEXT_MAX: Final[int] = 200
LEGACY_CLAUSE_TEXT_MAX: Final[int] = 8000

TASK_TYPES: Final[tuple[str, ...]] = ("task", "story", "customer", "email")
TASK_STATES: Final[tuple[str, ...]] = ("open", "working", "blocked", "waiting", "done", "cancelled", "needs_input")

ClauseText = Annotated[str, Field(min_length=1, max_length=CLAUSE_TEXT_MAX,
                                  description="A clause label in the agent's words (1..200, stored whole).")]
LegacyClauseText = Annotated[str, Field(min_length=1, max_length=LEGACY_CLAUSE_TEXT_MAX,
                                        description="A clause stored by signoffs_submission_resolve (1..8000).")]
TaskType = Literal[*TASK_TYPES]
TaskState = Literal[*TASK_STATES]


class NewTask(Contract):
    """A Task to create, under the names and bounds ``tasks_create`` takes (``tasks/operations.py:74-88``)."""

    title: Annotated[str, Field(min_length=1, max_length=1000)]
    task_type: TaskType | None = None
    overview: Annotated[str, Field(max_length=20000)] | None = None
    status: TaskState | None = None
    assignee_ids: list[UUID] | None = Field(default=None, max_length=100)
    due: date | None = None


class Rule(Contract):
    """Where the lasting rule an ask holds went: exactly one of the ID of what was filed, or ``one_time``."""

    id: Identity | None = None
    one_time: Literal[True] | None = None

    @model_validator(mode="after")
    def _filed_or_once(self):
        if (self.id is None) == (self.one_time is None):
            raise ValueError("give exactly one of id or one_time")
        return self


class ClauseItem(Contract):
    """What every item carries: the clause it belongs to (absent = a new clause) and, for a new clause, its label."""

    clause: ClauseName | None = None
    text: ClauseText | None = Field(
        default=None, description="The clause wording when this item starts a new clause (1..200).")
    rule: Rule | None = None

    @model_validator(mode="after")
    def _label_for_new_clause(self):
        if self.clause is None and self.text is None:
            raise ValueError("an item that starts a new clause carries its text (1..200)")
        return self


class OutcomeFields(Contract):
    """The outcome fields ``tasks_outcome_add`` requires; the server fills ``source_ref`` and ``evidence_key``.

    ``description`` and ``evidence_requirement`` are 1..2000 as ``tasks/outcomes.py`` has them; ``next_check_at`` is the
    host's ``WHEN`` (max 64), and ``due`` and ``outcome_key`` are optional because the server derives the key from the
    item key when absent.
    """

    description: Text
    evidence_requirement: Text
    next_actor_id: Identity
    next_check_at: When
    due: date | None = None
    outcome_key: OutcomeKey | None = None


class TaskChoice(Contract):
    """Exactly one of an existing ``task_id`` or a new ``task`` block."""

    task_id: Identity | None = None
    task: NewTask | None = None

    @model_validator(mode="after")
    def _exactly_one_task(self):
        if (self.task_id is None) == (self.task is None):
            raise ValueError("give exactly one of task_id or task")
        return self


class SharesReply(Contract):
    """What an item that waits for this turn's chat reply may add."""

    same_reply: list[Identity | int] | None = Field(default=None, max_length=20, description=(
        "The other messages the same chat reply covers, by event_id or source id; without this a reply awaited for several "
        "messages counts for none of them."))


class ToldItem(ClauseItem, SharesReply):
    """An item that says how the owner was told of it: at most one of the three, none while he was not."""

    reply_id: Identity | None = None
    pending_reply: Literal[True] | None = None
    not_needed: Literal[True] | None = None


class ResultItem(ToldItem):
    """``result``: done work, proven by an evidence ref."""

    kind: Literal["result"]
    evidence: Evidence


class AnswerItem(ClauseItem, SharesReply):
    """``answer``: a reply sent to the owner, named by the reply ID a read shows."""

    kind: Literal["answer"]
    reply_id: Identity | None = None
    pending_reply: Literal[True] | None = Field(default=None, description=(
        "v2.2: a same-turn answer in direct chat, before the reply row exists. Exactly one of reply_id or "
        "pending_reply. The server accepts it only for an owner_chat source; any other source puts the item in "
        "missing with the field reply_id. The host fills the reply ID when the turn's reply is recorded."))

    @model_validator(mode="after")
    def _reply_or_pending(self):
        if (self.reply_id is None) == (self.pending_reply is None):
            raise ValueError("give exactly one of reply_id or pending_reply")
        return self


class TrackItem(ClauseItem, OutcomeFields, TaskChoice):
    """``track``: tracked work, on an existing Task or a new one, with its outcome requirement."""

    kind: Literal["track"]


class DependencyItem(ClauseItem):
    """``dependency``: waiting on a typed ref, with the waiting outcome and next check.

    Two forms (v2.5). Ordubashy's full form names a Task (exactly one of ``task_id`` or
    ``task``) and the outcome fields. The short form, which any current recipient of a submission may send, is only
    ``ref`` to a Signoff: no Task and no outcome fields. Who may send which form is the server's check (Task-backed
    dependencies, track and blocker stay Ordubashy's).
    """

    kind: Literal["dependency"]
    ref: Ref
    task_id: Identity | None = None
    task: NewTask | None = None
    description: Text | None = None
    evidence_requirement: Text | None = None
    next_actor_id: Identity | None = None
    next_check_at: When | None = None
    due: date | None = None
    outcome_key: OutcomeKey | None = None

    @model_validator(mode="after")
    def _full_or_short_form(self):
        if self.task_id is not None and self.task is not None:
            raise ValueError("give exactly one of task_id or task")
        outcome = (self.description, self.evidence_requirement, self.next_actor_id, self.next_check_at)
        if self.task_id is None and self.task is None:
            if any(value is not None for value in (*outcome, self.due, self.outcome_key)):
                raise ValueError("the short form (no Task) carries no outcome fields")
            if self.ref.type != "signoff":
                raise ValueError("a dependency with no Task may only wait on a Signoff")
        elif any(value is None for value in outcome):
            raise ValueError("a Task-backed dependency needs description, evidence_requirement, next_actor_id and "
                             "next_check_at")
        return self


class BlockerItem(ToldItem, OutcomeFields, TaskChoice):
    """``blocker``: a blocked Task outcome, its blocker text, who acts and when to check."""

    kind: Literal["blocker"]
    blocker: Text


class InformationItem(ClauseItem):
    """``information``: recorded, nothing to act on."""

    kind: Literal["information"]


Item = Annotated[Union[ResultItem, AnswerItem, TrackItem, DependencyItem, BlockerItem, InformationItem],
                 Field(discriminator="kind")]


# ----- the write request ---------------------------------------------------------------------------------------------


class InboxResolveRequest(Contract):
    """``inbox_resolve``: one event or one source, its items, and the version the caller read.

    Exactly one of ``event_id`` or ``source``. With ``event_id`` the server derives the source; ``source`` is only
    for asks with no inbox event (chat, thread, note). ``items`` absent or empty resolves an ordinary notification: a
    plain receipt, never formal handling.

    ``expected_version`` is the row's ``source_version`` while the row shows one. It is refused with ``source``:
    owner messages are immutable, so there is nothing to fence, and the clause set is keyed on the source ID. With
    ``event_id`` it stays optional here because whether the event shows a source version is a property of the stored
    row (``inbox_events.source_revision`` is nullable); the server requires it whenever the row shows one and refuses a
    stale write with ``StaleVersion``.

    ``response_detail`` selects the compact receipt or the full one carrying full stable keys. ``complete`` (v2) is
    the caller's declaration that the clause set is whole; an owner kind with no items and no ``complete`` returns the
    current receipt and changes nothing.
    """

    schema_version: RequestVersion = SCHEMA_VERSION
    event_id: EventId | None = None
    source: Source | None = None
    expected_version: Annotated[int, Field(ge=1)] | None = None
    items: list[Item] | None = None
    complete: bool = Field(default=False, description=(
        "v2: the caller declares the clause set complete. The event is handled, atomically, only once complete was "
        "declared (in this or an earlier call; the declaration persists) and every recorded clause has a valid item. "
        "Allowed with event_id and with source; items may be empty beside it."))
    response_detail: Literal["compact", "full"] = "compact"

    @model_validator(mode="after")
    def _one_source(self):
        if (self.event_id is None) == (self.source is None):
            raise ValueError("give exactly one of event_id or source")
        if self.source is not None and self.expected_version is not None:
            raise ValueError("expected_version is forbidden with source: owner messages are immutable")
        return self


# ----- the receipt ---------------------------------------------------------------------------------------------------


class _Names(Contract):
    """What a receipt entry is about: a clause ``cN`` of an event, or (v2) a Task outcome by its public ID.

    An intake receipt names clauses. The receipt of ``tasks_update`` with ``evidence`` names the outcomes it touched,
    which have no clause; exactly one of the two is present.
    """

    clause: ClauseName | None = None
    outcome: PublicId | None = None

    @model_validator(mode="after")
    def _clause_or_outcome(self):
        if (self.clause is None) == (self.outcome is None):
            raise ValueError("give exactly one of clause or outcome")
        return self


class SavedItem(_Names):
    """One persisted item: its clause (or outcome) and kind, and the ID a later read shows (none for information).

    v2: ``kind`` also takes the three Watcher report kinds. A Watcher report entry names its item ``cN`` by position in
    the report and carries no ``id``.
    """

    kind: ItemKind | ReportKind
    id: Identity | None = None

    @model_validator(mode="after")
    def _report_items_carry_no_id(self):
        if self.kind in REPORT_KINDS and (self.id is not None or self.clause is None):
            raise ValueError("a Watcher report entry names its position cN and carries no id")
        return self


class FullSavedItem(SavedItem):
    """The full-detail entry: the same, plus the stable key."""

    key: Key


class MissingItem(_Names):
    """One unsaved item and exactly what it lacks."""

    kind: ItemKind
    fields: Annotated[list[Identity], Field(min_length=1)]


class ConflictItem(_Names):
    """One item refused for its key, with the reason."""

    kind: ItemKind
    reason: Text


class NextAction(Contract):
    """One valid action and the arguments it needs."""

    tool: Identity
    arguments: dict[str, Any] = Field(default_factory=dict)


class PendingItem(Contract):
    """v2.2: a clause waiting only on the host, not on the agent: a same-turn chat answer before its reply exists."""

    clause: ClauseName
    kind: Literal["answer"]


class CompactReceipt(Contract):
    """The one receipt shape: ``inbox_resolve``, Task progress updates and the Watcher report.

    For a Task progress update (``tasks_update`` with ``evidence``, v2) the entries name outcomes and ``event_state``
    summarizes the Task's outcomes: handled only when every outcome is settled (verified, owner-confirmed or waived);
    blocked when one is blocked; partial when some evidence or settlement exists and something remains; otherwise
    open. Its ``saved`` entries are {outcome, kind: result, id: the evidence ID}. For the
    Watcher report the entries are its items by position, ``event_state`` is handled and ``run_state`` done.
    """

    schema_version: Literal[2] = SCHEMA_VERSION
    saved: list[SavedItem] = Field(default_factory=list)
    remaining: list[ClauseName] = Field(default_factory=list)
    missing: list[MissingItem] = Field(default_factory=list)
    conflicts: list[ConflictItem] = Field(default_factory=list)
    pending: list[PendingItem] | None = Field(default=None, description=(
        "v2.2: clauses that stay in remaining but need nothing more from the agent; the host completes them."))
    event_state: EventState
    untold: str | None = Field(default=None, description="The results and blockers the owner has not been told of.")
    also_pending: str | None = Field(default=None, description="Other messages that wait for the same chat reply.")
    lasting_rule: str | None = Field(default=None, description="Words of the owner that read as a lasting rule.")
    run_state: RunState | None = None
    next_action: NextAction | None = Field(default=None, description=(
        "v2.4: present only on the receipt of an inbox_resolve on an owner message while no clause is recorded: the "
        "closing call (one information item plus complete: true)."))


class FullReceipt(CompactReceipt):
    """The ``response_detail=full`` variant: every saved entry also carries its full stable key."""

    saved: list[FullSavedItem] = Field(default_factory=list)


class StaleVersion(Contract):
    """The one stale-input refusal: one code, the current version, the current receipt, internal cause."""

    code: Literal["stale_version"] = "stale_version"
    current_version: Annotated[int, Field(ge=1)]
    receipt: CompactReceipt
    cause: StaleCause


# ----- the read ------------------------------------------------------------------------------------------------------


class InboxListRequest(Contract):
    """``inbox_list``: today's paging keeps working, and one ``event_id`` asks for the detail read."""

    schema_version: RequestVersion = SCHEMA_VERSION
    consumer_id: UUID | None = None
    after: Annotated[int, Field(ge=0)] = 0
    limit: Annotated[int, Field(ge=1, le=100)] = 20
    event_id: EventId | None = None
    response_detail: Literal["compact", "full"] = "compact"


class InboxListRow(Contract):
    """One compact row: the event's stable ID and state, its source version and submission, never owner text.

    ``kind`` is always present: one of the four owner kinds, or ``notification`` for an event with no owner input (an
    agent message, a dispatch, a Watcher report); ``event_type`` says which. An owner note on a record is
    ``owner_note``, not ``notification``, even when its inbox source_type is the record. ``notification`` is a row
    value only; the resolve request's ``source`` union keeps the four owner kinds, and a notification resolves by
    ``event_id``.
    """

    id: PublicId
    kind: RowKind
    status: RowStatus
    source_version: Annotated[int, Field(ge=1)] | None = None
    schema_version: int = Field(description="The row's own stored schema version.")
    owner_note: bool = False
    submission_id: Identity | None = None
    event_type: str
    summary: Annotated[str, Field(max_length=200)] | None = Field(default=None, description=(
        "v2: a short summary of the event, at most 200 characters (may be empty)."))


class UntoldItem(Contract):
    """v2.7: a result or blocker the owner was not told of, named as ``inbox_resolve`` takes it with ``source``."""

    kind: Literal[*SOURCE_KINDS]
    id: Identity
    clause: ClauseName
    title: ClauseText


class IdleItem(Contract):
    """v2.7: an open Task the owner asked for that nothing will bring up again."""

    id: Identity
    title: Annotated[str, Field(min_length=1, max_length=80)]


class InboxStatus(Contract):
    """v2: the counts that tell "nothing new", "nothing needs you" and "everything is accounted for" apart.

    ``new`` is always present. The others are present only for the current Ordubashy, and absent, never 0, for
    every other caller (v2.3). The oldest few ``untold`` and ``idle_work`` items are listed when there are any (v2.7).
    """

    new: Annotated[int, Field(ge=0)]
    needs_owner: Annotated[int, Field(ge=0)] | None = None
    unaccounted: Annotated[int, Field(ge=0)] | None = None
    needs_attention: Annotated[int, Field(ge=0)] | None = None
    blank_acknowledged: Annotated[int, Field(ge=0)] | None = None
    untold: Annotated[int, Field(ge=0)] | None = None
    untold_oldest: list[UntoldItem] | None = Field(default=None, max_length=5)
    idle_work: Annotated[int, Field(ge=0)] | None = None
    idle_work_oldest: list[IdleItem] | None = Field(default=None, max_length=5)


class InboxListResponse(Contract):
    """v2: the whole compact ``inbox_list`` answer: rows, the integer paging cursor, and the status counts.

    The server may return the older row fields beside these. This model is the target.
    """

    items: list[InboxListRow] = Field(default_factory=list)
    next_cursor: Annotated[int, Field(ge=0)] | None = None
    status: InboxStatus


class Ask(Contract):
    """A persisted clause with no valid disposition: the label the agent stored, cut to 200 when longer."""

    clause: ClauseName
    kind: ItemKind
    text: ClauseText
    text_cut: bool = Field(default=False, description="True only when a legacy clause longer than 200 was cut.")


class FullAsk(Contract):
    """The full-detail entry: a legacy clause longer than 200 is returned whole."""

    clause: ClauseName
    kind: ItemKind
    text: LegacyClauseText


def ask_from_clause(clause: str, kind: str, stored_text: str) -> Ask:
    """The compact ``asks`` entry for a stored clause: cut to 200, ``text_cut`` true only when it had to be cut."""
    return Ask(clause=clause, kind=kind, text=stored_text[:CLAUSE_TEXT_MAX],
               text_cut=len(stored_text) > CLAUSE_TEXT_MAX)


class Worker(Contract):
    """v2: one current Worker of a Task: an agent or a person. ``inactive`` is present, and true, only when it is."""

    id: PublicId
    name: Identity
    inactive: Literal[True] | None = None


class TaskView(Contract):
    """v2: the current state of a Task the event names (status, when it closed, Workers)."""

    id: PublicId
    title: Annotated[str, Field(min_length=1, max_length=1000)]
    status: TaskState
    closed_at: When | None = Field(default=None, description="Absent while open or when the closing time is unknown.")
    archived: Literal[True] | None = Field(default=None, description="Present, and true, only when the Task is archived.")
    workers: list[Worker] = Field(default_factory=list)


class InboxDetail(Contract):
    """The detail read ``inbox_list(event_id=...)``: the exact authorized input and what the event still needs.

    v2: ``tasks`` shows up to five readable Tasks the event names, and ``tasks_total`` how many readable ones there are.
    Unreadable Tasks are left out without a hint; both fields are absent when no readable Task is named.
    """

    input: dict[str, Any] = Field(description="The exact authorized input, never truncated.")
    source_version: Annotated[int, Field(ge=1)] | None = None
    asks: list[Ask] = Field(default_factory=list)
    links: list[Ref] = Field(default_factory=list)
    receipt_ids: list[Identity] = Field(default_factory=list)
    missing_evidence: list[MissingItem] = Field(default_factory=list)
    next_action: NextAction | None = None
    tasks: Annotated[list[TaskView], Field(max_length=5)] | None = None
    tasks_total: Annotated[int, Field(ge=1)] | None = None


class FullInboxDetail(InboxDetail):
    """The full detail variant: every ask carries its whole stored clause text."""

    asks: list[FullAsk] = Field(default_factory=list)


# ----- the Watcher ---------------------------------------------------------------------------------------------------


class Window(Contract):
    """The authorized run's time window, renamed from today's ``period``."""

    start: When
    end: When


class Ordubashy(Contract):
    """The configured Ordubashy recipient, as ``watcher/operations.py:107-113`` returns it today."""

    agent_id: Identity | None = None
    name: Identity | None = None


class WatcherOpening(Contract):
    """The scheduled opening: the authorized run, its window and the reads policy allows."""

    run_id: PublicId
    window: Window
    reads: list[Identity] = Field(description="The operation names policy allows this run to read.")
    now: When
    ordubashy: Ordubashy


class WatcherItem(Contract):
    """One report item: its kind, its text, and the evidence the owner can check.

    v2.6: ``record`` and ``check_receipt``. ``record`` is optional here, as every additive field is, but the
    ``watcher_report_send`` tool itself requires it and checks it against the records.
    """

    kind: ReportKind
    text: Annotated[str, Field(min_length=1, max_length=600)]
    evidence: Annotated[str, Field(min_length=1, max_length=600,
                                   description="The owner's exact words with time, or a record ID and title.")]
    record: Identity | None = Field(
        default=None, description="v2.6: the ID of the record the item stands on; the tool requires it.")
    check_receipt: Identity | None = Field(
        default=None, description="v2.6: what watcher_ask_check returned for the owner's or agent's message that record names.")


class WatcherReport(Contract):
    """The one report: the model supplies items and a summary, the host binds the run."""

    schema_version: RequestVersion = SCHEMA_VERSION
    items: Annotated[list[WatcherItem], Field(max_length=12)] = Field(default_factory=list)
    summary: Annotated[str, Field(min_length=1, max_length=4000)]
    window_receipt: Identity | None = Field(
        default=None, description="v2.6: what the last page of watcher_window_read returned; the tool requires it.")


class Promise(Contract):
    """v2: one promise the Watcher's ``watcher_promises_list`` reports; every listed one went wrong.

    A clause row carries ``source``, ``clause`` and (when the clause has a disposition) ``item_kind``. A row that comes
    only from a closed Task's outcome carries none of the three. ``text`` is agent wording, never owner text: the
    clause label, or the outcome's description, cut to 200 with ``text_cut``.
    """

    reason: PromiseReason
    text: ClauseText
    text_cut: bool = False
    at: When = Field(description="When the input was handled or the Task was closed.")
    source: Source | None = None
    clause: ClauseName | None = None
    item_kind: ItemKind | None = None
    task_id: PublicId | None = None
    outcome_id: PublicId | None = None
    signoff_id: PublicId | None = Field(default=None, description="Present when the missing target is a Signoff.")

    @model_validator(mode="after")
    def _clause_rows_name_their_source(self):
        if (self.source is None) != (self.clause is None):
            raise ValueError("a clause row carries both source and clause; an outcome row carries neither")
        if self.item_kind is not None and self.clause is None:
            raise ValueError("item_kind belongs to a clause row")
        return self


class WatcherPromises(Contract):
    """v2: ``watcher_promises_list``, a Watcher-only read with no arguments; the host binds the run and its window."""

    window: Window
    items: Annotated[list[Promise], Field(max_length=50)] = Field(default_factory=list)
    total: Annotated[int, Field(ge=0)]
    more: bool = False


# ----- Task progress evidence (v2) -----------------------------------------------------------------------------------


class TaskEvidence(Contract):
    """v2: one entry of ``tasks_update``'s optional ``evidence``: the outcome and what proves it.

    When ``evidence`` is given, ``tasks_update`` answers with the shared ``CompactReceipt`` naming outcomes.
    """

    outcome_id: PublicId
    evidence: Evidence
    next_actor_id: Identity | None = Field(default=None, description="v2.1: absent keeps the outcome's next actor.")
    next_check_at: When | None = Field(default=None, description="v2.1: absent keeps the outcome's next check.")


# ----- JSON Schema export --------------------------------------------------------------------------------------------


def json_schemas() -> dict[str, dict[str, Any]]:
    """The JSON Schema of every exported contract, keyed by its stable name.

    The snapshot test commits the result for each ``SCHEMA_VERSION`` (contracts-v1.json, contracts-v2.json); a changed schema is a new version, never a silent
    edit. ``inbox_resolve_request`` carries one structural rule a pydantic model cannot express as a field bound:
    ``expected_version`` is forbidden beside ``source`` (Draft 2020-12 ``if``/``then``). The other half of that rule, that a
    version is required once the stored event shows one, is server-side and named in the docstring.
    """
    schemas = {name: model.model_json_schema() for name, model in (
        ("inbox_resolve_request", InboxResolveRequest),
        ("inbox_list_request", InboxListRequest),
        ("inbox_list_row", InboxListRow),
        ("inbox_list_response", InboxListResponse),
        ("inbox_detail", InboxDetail),
        ("full_inbox_detail", FullInboxDetail),
        ("compact_receipt", CompactReceipt),
        ("full_receipt", FullReceipt),
        ("stale_version", StaleVersion),
        ("watcher_opening", WatcherOpening),
        ("watcher_report", WatcherReport),
        ("watcher_promises", WatcherPromises),
        ("task_evidence", TaskEvidence),
    )}
    schemas["inbox_resolve_request"] = {
        **schemas["inbox_resolve_request"],
        "if": {"required": ["source"]},
        "then": {"not": {"required": ["expected_version"]}},
        "description": "expected_version is absent with source (owner messages are immutable); with event_id the "
                       "server requires it whenever the stored event shows a source_version.",
    }
    return schemas