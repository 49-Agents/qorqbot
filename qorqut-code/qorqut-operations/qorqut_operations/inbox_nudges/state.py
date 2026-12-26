"""The stored state behind ``InboxNudges``: a need per agent, its attempts and the evidence of what became of them.

An event is announced once to a conversation, which is the provider and conversation id of a binding, whatever process holds it. The
``submitted`` and ``uncertain`` attempts of a conversation cover their events, unless their session ended without reading them
(``unread``). Time and observations never make a covered event due again; the policy only paces the notices that are due. An event
the host typed to a conversation by another route (``Visibility.given``) counts as told to that conversation.

A notice that holds an urgent event (``Visibility.urgent``) does not wait out the spacing between two notices, only
``URGENT_GATHER_SECONDS`` from the first urgent event it holds, so a burst of them comes in one."""

from __future__ import annotations

from dataclasses import astuple, dataclass
from datetime import datetime, timedelta
import json

from qorqut_operations.contracts import DomainError, canonical_hash, new_id, utc_text
from .contracts import (ATTEMPT_STATES, DEFERRED, FAILED, IDLE, PENDING, PREPARED, STALE, SUBMITTED, UNAVAILABLE, UNCERTAIN, Binding,
                        Observation, Outcome, Reservation, Visibility, Waiting, source_key)

SAMPLE = 100  # events in one attempt
SCAN_PAGE = 200
SCAN_ROWS = 2000  # deliveries read in one pass
# What the host calls urgent waits only this long after the first of it, so a burst is one notice.
URGENT_GATHER_SECONDS = 5
TRAILING = 12  # attempts looked at to count those in a row that failed
# Seconds to the second try after a notice that did not arrive.
RETRY = {DEFERRED: 5, FAILED: 30, UNAVAILABLE: 60}
STATUS_NOTE = ("Submitted means the notice was sent to the native session; it does not mean the agent read its inbox or "
               "handled anything. Only an exact acknowledgement does.")
_IN_CONVERSATION = "json_extract(a.binding_json,'$.provider')=? AND json_extract(a.binding_json,'$.conversation_id')=?"


@dataclass(frozen=True)
class Policy:
    minimum_repeat_seconds: float = 60  # between two notices to an agent that may have arrived
    backoff_cap_seconds: float = 300
    urgent_gather_seconds: float = URGENT_GATHER_SECONDS

    def __post_init__(self):
        if any(type(value) not in (int, float) or not 0 <= value < float("inf") for value in astuple(self)):
            raise ValueError("Nudge pacing values are finite nonnegative numbers")


@dataclass(frozen=True)
class Scan:
    ids: tuple[int, ...]  # of the events the agent may read, ascending
    incomplete: bool = False  # some pending deliveries were not read
    empty: bool = False  # it is certain that nothing is pending
    after: int = 0  # the event id it started behind
    next: int = 0  # where the next pass starts; 0 is the beginning


@dataclass(frozen=True)
class Facts:
    """What a read unit found out for ``prepare``, so that no host code runs while the writer is held."""

    scan: Scan  # of the events that the conversation was not told of
    active: bool
    announced: bool = False  # nothing is new, but events that it was told of still wait
    urgent_since: str | None = None  # when the first urgent event of the window was recorded

    @property
    def nothing_to_do(self):
        return self.scan.empty and self.scan.after == 0 and not self.announced and not self.active


def _need(uow, agent_id):
    row = uow.connection.execute("SELECT * FROM inbox_nudge_needs WHERE agent_id=?", (agent_id,)).fetchone()
    return row and dict(row)


def _attempts(uow, condition, *values):
    return uow.connection.execute(f"SELECT * FROM inbox_nudge_attempts WHERE {condition}", values).fetchall()


def _attempt(uow, attempt_id):
    if found := _attempts(uow, "id=?", attempt_id):
        return found[0]
    raise DomainError("not_found", "Nudge attempt is unavailable")


def _view(row):
    def decoded(*names):
        return {name: json.loads(row[name + "_json"] or "null") for name in names}

    return {"attempt_id": row["id"], **{name: row[name] for name in ("agent_id", "cycle", "sequence", "kind", "state", "reason")},
            "source_key": source_key(row["id"]), **decoded("binding", "event_ids", "progress"), "prepared_at": row["prepared_at"],
            "settled_at": row["settled_at"], **decoded("outcome")}


def _marks(values):
    return ",".join("?" * len(values))


def _conversation(binding):
    return binding.provider, binding.conversation_id


def _covering(states=(SUBMITTED, UNCERTAIN)):
    """SQL for the event ids that a conversation was told of; its parameters are the agent and the conversation."""
    return ("SELECT j.value FROM inbox_nudge_attempts a, json_each(a.event_ids_json) j WHERE a.agent_id=? "
            f"AND a.state IN ({','.join(map(repr, states))}) AND {_IN_CONVERSATION} AND j.type='integer' "
            "AND NOT EXISTS (SELECT 1 FROM inbox_nudge_evidence v WHERE v.attempt_id=a.id AND v.state='stale')")


def _covered(uow, agent_id, conversation, event_ids, *states):
    return {row[0] for row in uow.connection.execute(f"{_covering(*states)} AND j.value IN ({_marks(event_ids)})",
                                                     (agent_id, *conversation, *event_ids))}


def _pending(uow, agent_id, condition, *values):
    return uow.connection.execute(
        "SELECT e.* FROM inbox_events e JOIN inbox_deliveries d ON d.event_id=e.id "
        f"WHERE d.agent_id=? AND d.acknowledged_at IS NULL AND {condition}", (agent_id, *values)).fetchall()


def _authorized(uow, port, agent_id, events):
    granted = port.authorized(uow, agent_id, events) if events else ()
    return {event["id"] for event in events} & {identity for identity in granted if type(identity) is int}


def _scan(uow, port: Visibility, agent_id, conversation=None, *, told=False, after=0, limit=SAMPLE):
    """Reads the deliveries behind event ``after``: all, or those that the conversation was not told of, or with ``told`` was."""
    def read(start, size):
        condition, values = "d.event_id>?", [start]
        if conversation:
            condition += f" AND d.event_id {'' if told else 'NOT '}IN ({_covering()} AND j.value>?)"
            values += [agent_id, *conversation, start]
        return _pending(uow, agent_id, f"{condition} ORDER BY d.event_id LIMIT ?", *values, size)

    found, position = [], after
    for start in range(0, SCAN_ROWS, SCAN_PAGE):
        size = min(SCAN_PAGE, SCAN_ROWS - start)
        events = read(position, size)
        granted = _authorized(uow, port, agent_id, events)
        if conversation and not told and granted:
            granted -= port.given(uow, agent_id, conversation, granted)
        for index, event in enumerate(events, 1):
            position = event["id"]
            if position in granted:
                found.append(position)
                if len(found) == limit and (index < len(events) or index == size):
                    return Scan(tuple(found), incomplete=True, after=after, next=position)
        if len(events) < size:
            # A pass that started later proves an empty inbox only when nothing lies before its start either.
            empty = not found and (after == 0 or not read(0, 1))
            return Scan(tuple(found), incomplete=after != 0 and not empty, empty=empty, after=after)
    return Scan(tuple(found), incomplete=True, after=after, next=position)


def gather(uow, port: Visibility, agent_id: str, binding: Binding | None) -> Facts:
    need, conversation = _need(uow, agent_id), binding and _conversation(binding)
    scan = _scan(uow, port, agent_id, conversation, after=need["scan_after"] if need else 0)
    # Nothing is eligible: whatever is still pending, the conversation was told, by a notice or by another route.
    announced = bool(conversation and scan.empty and not _scan(uow, port, agent_id, limit=1).empty)
    urgent_since = None
    if binding and scan.ids:
        events = _pending(uow, agent_id, f"e.id IN ({_marks(scan.ids)})", *scan.ids)
        urgent = port.urgent(uow, agent_id, events)
        urgent_since = min((event["created_at"] for event in events if event["id"] in urgent), default=None)
    return Facts(scan, bool(need and need["active"]), announced, urgent_since)


def _evidence_text(evidence):
    return json.dumps(evidence, sort_keys=True, separators=(",", ":"))


def _record(uow, attempt, evidence, now, *, allowed=True):
    """Settles an attempt with its evidence; the same evidence again changes nothing."""
    digest, text = canonical_hash(evidence), _evidence_text(evidence)
    seen = uow.connection.execute("SELECT 1 FROM inbox_nudge_evidence WHERE attempt_id=? AND evidence_hash=?", (attempt["id"], digest))
    if seen.fetchone() is None:
        if not allowed:
            raise DomainError("outcome_conflict", "A settled nudge effect cannot be replaced by different evidence")
        uow.connection.execute("INSERT INTO inbox_nudge_evidence(attempt_id,evidence_hash,state,outcome_json,recorded_at) VALUES(?,?,?,?,?)",
                               (attempt["id"], digest, evidence["state"], text, now))
        uow.connection.execute(
            "UPDATE inbox_nudge_attempts SET state=?,reason=?,settled_at=COALESCE(settled_at,?),outcome_json=? WHERE id=?",
            (evidence["state"], evidence["reason"][:200], now, text, attempt["id"]))
    return _view(_attempt(uow, attempt["id"]))


def cancel(uow, attempt_id: str, reason: str, now: str) -> dict:
    uow.require_write()
    attempt = _attempt(uow, attempt_id)
    if attempt["state"] != PREPARED:
        return _view(attempt)
    receipt = {"effect": "none", "binding": json.loads(attempt["binding_json"])}
    return _record(uow, attempt, {"state": STALE, "reason": reason, "receipt": receipt}, now)


def settle(uow, attempt_id: str, outcome: Outcome, now: str) -> dict:
    uow.require_write()
    attempt = _attempt(uow, attempt_id)
    evidence = outcome.evidence(Binding.of(json.loads(attempt["binding_json"])))
    return _record(uow, attempt, evidence, now, allowed=attempt["state"] == PREPARED
                   or (attempt["state"], outcome.state) == (UNCERTAIN, SUBMITTED))


def unread(uow, attempt_id: str, now: str) -> None:
    """The session ended without reading the notice, as its finished transcript shows: the events are due again. The attempt
    keeps its state, since the transport did send it."""
    uow.require_write()
    evidence = {"state": STALE, "reason": "ended_unread"}
    uow.connection.execute(
        "INSERT OR IGNORE INTO inbox_nudge_evidence(attempt_id,evidence_hash,state,outcome_json,recorded_at) VALUES(?,?,?,?,?)",
        (attempt_id, canonical_hash(evidence), STALE, _evidence_text(evidence), now))


def open_notices(uow, agent_id: str, binding_id: str) -> list[str]:
    """The attempts for one exact session that name an event which still waits."""
    return [row[0] for row in uow.connection.execute(
        "SELECT a.id FROM inbox_nudge_attempts a WHERE a.agent_id=? AND a.state IN ('prepared','submitted','uncertain') "
        "AND json_extract(a.binding_json,'$.binding_id')=? AND EXISTS (SELECT 1 FROM json_each(a.event_ids_json) j "
        "JOIN inbox_deliveries d ON d.event_id=j.value WHERE d.agent_id=a.agent_id AND d.acknowledged_at IS NULL) "
        "ORDER BY a.sequence", (agent_id, binding_id))]


def ended_unread(uow, attempt_id: str) -> bool:
    """Whether ``unread`` was recorded for this attempt."""
    return uow.connection.execute("SELECT 1 FROM inbox_nudge_evidence WHERE attempt_id=? AND state=? "
                                  "AND json_extract(outcome_json,'$.reason')='ended_unread'", (attempt_id, STALE)).fetchone() is not None


def unsettled(uow, agent_id: str | None, states) -> list[dict]:
    if not states or not set(states) <= set(ATTEMPT_STATES):
        raise DomainError("validation_error", "Name attempt states to look for")
    # Literals, so that the partial index of reservations serves.
    wanted = " OR ".join(f"state='{state}'" for state in states)
    mine, values = (" AND agent_id=?", (agent_id,)) if agent_id else ("", ())
    return [_view(row) for row in _attempts(uow, f"({wanted}){mine} ORDER BY agent_id,sequence", *values)]


def _open_need(uow, agent_id, now, *, active, scan_after=0):
    """``cycle`` counts how often the need became active."""
    uow.connection.execute(
        "INSERT INTO inbox_nudge_needs(agent_id,cycle,active,opened_at,opened_at_first,updated_at,scan_after) VALUES(?,?,?,?,?,?,?)",
        (agent_id, int(active), int(active), now, now, now, scan_after))
    return _need(uow, agent_id)


def _change_need(uow, need, now, **values):
    values = {name: value for name, value in values.items() if need[name] != value}
    if values:
        values["updated_at"] = now
        uow.connection.execute(f"UPDATE inbox_nudge_needs SET {','.join(f'{name}=?' for name in values)} WHERE agent_id=?",
                               (*values.values(), need["agent_id"]))
    return need | values


def _refresh_need(uow, need, facts, agent_id, now):
    if facts.scan.ids or facts.announced:
        if need is None:
            return _open_need(uow, agent_id, now, active=True)
        if not need["active"]:
            return _change_need(uow, need, now, active=1, cycle=need["cycle"] + 1, opened_at=now, reason=None)
    elif facts.scan.empty and need and need["active"]:
        for attempt in _attempts(uow, "agent_id=? AND state='prepared'", agent_id):
            cancel(uow, attempt["id"], "no_pending_events", now)
        return _change_need(uow, need, now, active=0, reason=None)
    return need


def retry_delay(state: str, streak: int, policy: Policy = Policy()) -> float:
    """Seconds to wait after ``streak`` notices in a row did not arrive, the last of them ending in ``state``."""
    return min(policy.backoff_cap_seconds, RETRY[state] * 2 ** max(0, streak - 1))


def add_seconds(text, seconds):
    return utc_text(datetime.fromisoformat(text) + timedelta(seconds=seconds))


def _decide(uow, agent_id, binding, now, policy, urgent_since):
    if binding is None:
        return Waiting("offline")
    if _attempts(uow, "agent_id=? AND state='prepared'", agent_id):
        return Waiting("reserved")
    arrived = _attempts(uow, "agent_id=? AND state IN ('submitted','uncertain') ORDER BY sequence DESC LIMIT 1", agent_id)
    if urgent_since is not None:
        due = add_seconds(urgent_since, policy.urgent_gather_seconds)
        if now < due:
            return Waiting("gathering", due)
    elif arrived:
        due = add_seconds(arrived[0]["settled_at"] or arrived[0]["prepared_at"], policy.minimum_repeat_seconds)
        if now < due:
            return Waiting("minimum_spacing", due)
    recent, streak = _attempts(uow, "agent_id=? ORDER BY sequence DESC LIMIT ?", agent_id, TRAILING), 0
    for attempt in recent:
        if attempt["state"] not in RETRY or attempt["session_key"] != binding.session_key:
            break
        streak += 1
    if streak:
        due = add_seconds(recent[0]["settled_at"], retry_delay(recent[0]["state"], streak, policy))
        if now < due:
            return Waiting("retry_later", due)
    if not arrived:
        return "initial"
    known = uow.connection.execute("SELECT 1 FROM inbox_nudge_attempts a WHERE a.agent_id=? AND a.state IN ('submitted','uncertain') "
                                   f"AND {_IN_CONVERSATION} LIMIT 1", (agent_id, *_conversation(binding))).fetchone()
    return "follow_up" if known else "new_session"


def prepare(uow, facts: Facts, agent_id: str, binding: Binding | None, observation: Observation, now: str,
            policy: Policy) -> Reservation | Waiting:
    uow.require_write()
    scan, need = facts.scan, _refresh_need(uow, _need(uow, agent_id), facts, agent_id, now)

    def wait(waiting):
        if need and need["active"]:
            _change_need(uow, need, now, reason=waiting.reason)
        return waiting

    if not scan.ids:
        if need:
            need = _change_need(uow, need, now, scan_after=scan.next)
        elif scan.next:
            need = _open_need(uow, agent_id, now, active=False, scan_after=scan.next)
        if not scan.empty:
            return wait(Waiting("scan_incomplete"))
        return wait(Waiting("coalesced")) if facts.announced else Waiting("idle", status=IDLE)
    kind = _decide(uow, agent_id, binding, now, policy, facts.urgent_since)
    if isinstance(kind, Waiting):
        return wait(kind)  # the next pass starts where this one did and finds the same events
    # Another caller may have announced some of them since they were read.
    told = _covered(uow, agent_id, _conversation(binding), scan.ids)
    event_ids = tuple(identity for identity in scan.ids if identity not in told)
    if not event_ids:
        return wait(Waiting("coalesced"))
    attempt_id, sequence = new_id(), need["next_sequence"]
    uow.connection.execute(
        "INSERT INTO inbox_nudge_attempts(id,agent_id,cycle,sequence,kind,binding_json,session_key,event_ids_json,progress_json,state,"
        "prepared_at) VALUES(?,?,?,?,?,?,?,?,?,'prepared',?)",
        (attempt_id, agent_id, need["cycle"], sequence, kind, json.dumps(binding.public(), sort_keys=True), binding.session_key,
         json.dumps(event_ids), json.dumps(observation.public(), sort_keys=True), now))
    _change_need(uow, need, now, scan_after=scan.next, next_sequence=sequence + 1, reason=None)
    return Reservation(attempt_id, agent_id, need["cycle"], sequence, kind, binding, event_ids)


def check(uow, port: Visibility, attempt_id: str, binding) -> str | None:
    """Why the reservation can no longer be used for this session, or None. Events handled meanwhile drop out, but each that
    still waits must be one that the agent may read and that no other notice told the conversation of."""
    attempt = next(iter(_attempts(uow, "id=?", attempt_id)), None)
    if attempt is None or attempt["state"] != PREPARED:
        return "not_reserved"
    try:
        binding = Binding.of(binding)
    except DomainError:
        return "binding_invalid"
    if binding.public() != json.loads(attempt["binding_json"]):
        return "binding_changed"
    agent_id, event_ids = attempt["agent_id"], json.loads(attempt["event_ids_json"])
    events = _pending(uow, agent_id, f"e.id IN ({_marks(event_ids)})", *event_ids)
    waiting = [event["id"] for event in events]
    due = (_authorized(uow, port, agent_id, events) - _covered(uow, agent_id, _conversation(binding), waiting)
           - port.given(uow, agent_id, _conversation(binding), waiting))
    return None if waiting and due == {*waiting} else "coverage_handled"


def candidates(uow, agent_ids) -> list[str]:
    return [agent_id for agent_id in agent_ids if uow.connection.execute(
        "SELECT EXISTS (SELECT 1 FROM inbox_nudge_needs WHERE agent_id=? AND active=1) "
        "OR EXISTS (SELECT 1 FROM inbox_deliveries WHERE agent_id=? AND acknowledged_at IS NULL)", (agent_id, agent_id)).fetchone()[0]]


def status(uow, port: Visibility, agent_id: str, *, limit: int, binding) -> dict:
    """``state`` says ``submitted`` or ``uncertain`` only when the conversation was told of everything that waits, and all of it
    was read here. With ``more`` the counts are lower bounds."""
    binding, need = None if binding is None else Binding.of(binding, agent_id), _need(uow, agent_id)
    attempts = [_view(row) for row in _attempts(uow, "agent_id=? ORDER BY sequence DESC LIMIT ?", agent_id, max(1, limit))]
    latest = attempts[0] if attempts else {"state": None, "reason": None}
    if binding is None and attempts:
        binding = Binding.of(latest["binding"])
    conversation = binding and _conversation(binding)
    new = _scan(uow, port, agent_id, conversation)
    told = _scan(uow, port, agent_id, conversation, told=True) if conversation else Scan((), empty=True)
    unsure = {*told.ids} - _covered(uow, agent_id, conversation, told.ids, (SUBMITTED,)) if told.ids else ()
    active = need is not None and need["active"]
    state, reason = IDLE, need["reason"] if active else None
    if not new.empty:
        state, reason = PENDING, latest["reason"] or reason if latest["state"] not in (SUBMITTED, UNCERTAIN) else reason
        if latest["state"] in (*RETRY, STALE):
            state = DEFERRED if latest["state"] == FAILED else latest["state"]
    elif told.incomplete and not unsure:
        state, reason = PENDING, "scan_incomplete"
    elif told.ids:
        state, reason = UNCERTAIN if unsure else SUBMITTED, reason or latest["reason"]
    elif conversation and _scan(uow, port, agent_id, limit=1).ids:
        state, reason = SUBMITTED, None  # told by another route (``Visibility.given``)
    else:
        reason = None
    return {"agent_id": agent_id, "state": state, "reason": reason, "cycle": need["cycle"] if need else 0, "active": state != IDLE,
            "pending": len(new.ids) + len(told.ids), "more": new.incomplete or told.incomplete, "unannounced": len(new.ids),
            "announced": len(told.ids) - len(unsure), "possibly_announced": len(unsure),
            "opened_at": need["opened_at"] if active and state != IDLE else None, "attempts": attempts[:limit], "note": STATUS_NOTE}
