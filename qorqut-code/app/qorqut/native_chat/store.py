"""Rows of the native Chat tables. Every function takes the open connection of a unit of work; the caller owns the transaction."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import timedelta, timezone
import hashlib
import json
import threading

from qorqut_operations.contracts import DomainError, new_id, utc_now
from qorqut_operations.storage.database import labelled

from qorqut.agents.global_scope import global_profile_data

from .contracts import (FINAL_STATES, ORIGIN_OWNER, RUNTIME_PROVIDERS, STATE_SUBMITTED, STATE_SUBMITTING, STATE_UNCERTAIN,
                        STATE_UNDELIVERED, STATE_WAITING, SessionBinding, TYPE_CHAT, TYPE_TELEGRAM, aware_time)
from .projection import Lineage, ORIGIN_UNKNOWN, digest as json_digest

PREVIEW_CHARS = 180
LOOKUP_CHUNK = 500
# How long after a private input settled an unmatched user turn is still withheld as possibly that input.
PRIVATE_MARGIN_SECONDS = 120


@contextmanager
def writes(runtime, operation):
    """Refused while writes are closed (maintenance)."""
    with runtime.database.transaction(operation=operation) as uow:
        runtime.application.ensure_writes_open(uow)
        yield uow


@contextmanager
def reads(database, label):
    with labelled(database, "native_chat." + label), database.read() as uow:
        yield uow


def rows(cursor) -> list[dict]:
    return [dict(row) for row in cursor.fetchall()]


def _one(conn, sql, *values) -> dict | None:
    row = conn.execute(sql, values).fetchone()
    return dict(row) if row else None


def _all(conn, sql, *values) -> list[dict]:
    return rows(conn.execute(sql, values))


def _marks(values) -> str:
    return ",".join("?" * len(values))


def _insert(conn, table, **values) -> None:
    conn.execute(f"INSERT INTO {table}({','.join(values)}) VALUES({_marks(values)})", tuple(values.values()))


def _dump(value) -> str:
    return json.dumps(value, separators=(",", ":"), sort_keys=True)


def _reason(text) -> str | None:
    return (text or "")[:200] or None


_ELIGIBILITY = "profile_status", "principal_kind", "principal_active"
_PROFILES = ("SELECT p.agent_id,p.name,p.workspace,p.profile_json,p.revision,p.status AS profile_status,"
             "pr.kind AS principal_kind,pr.active AS principal_active "
             "FROM agent_profiles p LEFT JOIN principals pr ON pr.id=p.agent_id WHERE ")


def _operates(row) -> bool:
    return global_profile_data({"status": row["profile_status"], "kind": row["principal_kind"], "active": row["principal_active"],
                                "profile_json": row["profile_json"]}) is not None


def _without_eligibility(row) -> dict:
    return {name: value for name, value in dict(row).items() if name not in _ELIGIBILITY}


def _profile(row, paths) -> dict:
    profile = _without_eligibility(row)
    if paths is not None:
        from qorqut.composition.locations import agent_workspace_of
        # The registered identity selects the workspace, never the stored column.
        profile["workspace"] = str(agent_workspace_of(paths, profile["agent_id"]))
    return profile


def active_profile(conn, agent_id: str, paths=None, *, any_status: bool = False):
    """``any_status`` includes retired profiles; the caller authorizes that."""
    row = conn.execute(_PROFILES + "p.agent_id=?" + ("" if any_status else " AND p.status='active'"), (agent_id,)).fetchone()
    return _profile(row, paths) if row and (any_status or _operates(row)) else None


def observed_agents(conn, paths) -> list[dict]:
    found = conn.execute(_PROFILES + "p.status='active' ORDER BY p.agent_id")
    return [_profile(row, paths) for row in found if _operates(row)]


def profile_runtime(profile) -> str | None:
    runtime = json.loads(profile["profile_json"]).get("runtime")
    return runtime if runtime in RUNTIME_PROVIDERS else None


def profile_label(profile) -> str:
    data = json.loads(profile["profile_json"])
    return data.get("display_name") or data.get("name") or profile["name"]


_COUNTERS = "SELECT * FROM native_agent_counters WHERE agent_id=?"
# The agents this thread advanced since ``take_bumped``.
_BUMPED = threading.local()


def ensure_counters(conn, agent_id: str):
    conn.execute("INSERT OR IGNORE INTO native_agent_counters(agent_id,updated_at) VALUES(?,?)", (agent_id, utc_now()))
    return conn.execute(_COUNTERS, (agent_id,)).fetchone()


def counters(conn, agent_id: str) -> dict:
    return _one(conn, _COUNTERS, agent_id) or {"agent_id": agent_id, **dict.fromkeys(
        ("session_generation", "completion_sequence", "input_sequence", "work_sequence", "user_sequence", "revision"), 0)}


def _advance(conn, agent_id, name, also="") -> int:
    ensure_counters(conn, agent_id)
    return conn.execute(f"UPDATE native_agent_counters SET {name}={name}+1,{also}updated_at=? WHERE agent_id=? RETURNING {name}",
                        (utc_now(), agent_id)).fetchone()[0]


def take_bumped() -> set:
    agents, _BUMPED.agents = getattr(_BUMPED, "agents", None), set()
    return agents or set()


def bump(conn, agent_id: str) -> int:
    """Advance the position of the agent's Chat stream, after every change a viewer can see."""
    changed = _advance(conn, agent_id, "revision")
    _BUMPED.agents = (getattr(_BUMPED, "agents", None) or set()) | {agent_id}
    return changed


def revision(conn, agent_id: str) -> int:
    return counters(conn, agent_id)["revision"]


def newest_sequence(conn, agent_id: str) -> int:
    return counters(conn, agent_id)["completion_sequence"]


# ----- sessions

_BINDING = "id", "agent_id", "provider", "conversation_id", "generation", "transport", "process_pid", "process_started", "owner"


def binding_of(row) -> SessionBinding:
    return SessionBinding(*(row[name] for name in _BINDING), row["transcript_path"])


def get_session(conn, session_id: str):
    return _one(conn, "SELECT * FROM native_sessions WHERE id=?", session_id)


def public_bindings(conn, session_ids) -> dict[str, dict]:
    wanted = sorted(set(filter(None, session_ids)))
    if not wanted:
        return {}
    found = _all(conn, f"SELECT * FROM native_sessions WHERE id IN ({_marks(wanted)})", *wanted)
    return {row["id"]: binding_of(row).public() for row in found}


def latest_session(conn, agent_id: str):
    return _one(conn, "SELECT * FROM native_sessions WHERE agent_id=? ORDER BY generation DESC LIMIT 1", agent_id)


def live_session(conn, agent_id: str):
    row = latest_session(conn, agent_id)
    return row if row and row["ended_at"] is None else None


def open_sessions(conn) -> list[dict]:
    return _all(conn, "SELECT * FROM native_sessions WHERE ended_at IS NULL ORDER BY agent_id")


def unfinalized_sessions(conn) -> list[dict]:
    return _all(conn, "SELECT * FROM native_sessions WHERE ended_at IS NOT NULL AND final_captured_at IS NULL "
                "ORDER BY agent_id,generation")


def same_session(row, observation) -> bool:
    """Leaves the transcript path out: it may appear later."""
    names = {"provider": "provider", "conversation_id": "conversation_id", "transport": "transport", "process_pid": "pid",
             "process_started": "started", "owner": "owner"}
    return all(row[name] == getattr(observation, seen) for name, seen in names.items())


def attach_transcript(conn, session: dict, path: str) -> None:
    conn.execute("UPDATE native_sessions SET transcript_path=? WHERE id=? AND transcript_path IS NULL", (path, session["id"]))


def create_session(conn, observation, now: str) -> dict:
    agent_id, identity = observation.agent_id, new_id()
    generation = _advance(conn, agent_id, "session_generation")
    _insert(conn, "native_sessions", id=identity, agent_id=agent_id, provider=observation.provider,
            conversation_id=observation.conversation_id, generation=generation, transport=observation.transport,
            process_pid=observation.pid, process_started=observation.started, owner=observation.owner,
            transcript_path=observation.transcript_path, observed_at=now, verified_at=now)
    bump(conn, agent_id)
    return get_session(conn, identity)


def touch_session(conn, session_id: str, now: str) -> None:
    conn.execute("UPDATE native_sessions SET verified_at=? WHERE id=? AND ended_at IS NULL", (now, session_id))


def end_session(conn, session_id: str, reason: str, now: str) -> bool:
    """Close a binding and settle its inputs: a claimed one, or the message the session was opened with, may have been typed
    and becomes uncertain; a waiting Chat message waits for the next session, except ``/exit``; the rest is undelivered."""
    session, reason = get_session(conn, session_id), reason[:120]
    if session is None or session["ended_at"] is not None:
        return False
    conn.execute("UPDATE native_sessions SET ended_at=?,end_reason=? WHERE id=? AND ended_at IS NULL", (now, reason, session_id))
    evidence = {"session_end": reason}
    for item in _all(conn, "SELECT * FROM native_inputs WHERE session_id=? AND state IN ('waiting','submitting') ORDER BY sequence",
                     session_id):
        if item["state"] == STATE_WAITING:
            if not json.loads(item["metadata_json"]).get("opened_session"):
                if item["input_type"] != TYPE_CHAT or (item["body"] or "").strip() == "/exit":
                    settle_input(conn, item["id"], STATE_UNDELIVERED, "session_ended", evidence, (STATE_WAITING,))
                continue
            settle_input(conn, item["id"], STATE_SUBMITTING, "claimed", {}, (STATE_WAITING,))
        settle_input(conn, item["id"], STATE_UNCERTAIN, "session_ended_during_submit", evidence, (STATE_SUBMITTING,))
    bump(conn, session["agent_id"])
    return True


def mark_final_captured(conn, session_id: str, now: str) -> None:
    conn.execute("UPDATE native_sessions SET final_captured_at=? WHERE id=? AND final_captured_at IS NULL", (now, session_id))


# ----- captures

_CONVERSATION = "agent_id=? AND provider=? AND conversation_id=?"


def get_capture(conn, agent_id: str, provider: str, conversation_id: str):
    return _one(conn, "SELECT * FROM native_captures WHERE " + _CONVERSATION, agent_id, provider, conversation_id)


def ensure_capture(conn, session: dict) -> dict:
    now, identity = utc_now(), (session["agent_id"], session["provider"], session["conversation_id"])
    conn.execute("INSERT OR IGNORE INTO native_captures(agent_id,provider,conversation_id,transcript_path,session_id,created_at,updated_at) "
                 "VALUES(?,?,?,?,?,?,?)", (*identity, session["transcript_path"], session["id"], now, now))
    return get_capture(conn, *identity)


def capture_changes(capture: dict, **values) -> dict:
    def same(name, value):
        if name != "index_state_json":
            return capture[name] == value
        try:
            return json.loads(capture[name]) == json.loads(value)
        except ValueError:
            return False
    return {name: value for name, value in values.items() if not same(name, value)}


def update_capture(conn, capture: dict, **values) -> None:
    values["updated_at"] = utc_now()
    conn.execute(f"UPDATE native_captures SET {','.join(name + '=?' for name in values)} WHERE {_CONVERSATION}",
                 (*values.values(), capture["agent_id"], capture["provider"], capture["conversation_id"]))


def agent_captures(conn, agent_id: str) -> list[dict]:
    return _all(conn, "SELECT * FROM native_captures WHERE agent_id=? ORDER BY created_at,conversation_id", agent_id)


# ----- inputs

def chat_source_key(principal_id: str, key: str) -> str:
    return f"chat:{principal_id}:{key}"


def _owner_key(row) -> str | None:
    prefix = chat_source_key(row["principal_id"], "")
    return row["source_key"][len(prefix):] if row["source_key"].startswith(prefix) else None


def chat_key(row: dict) -> str | None:
    """The idempotency key the owner sent; other producers' source keys are never shown."""
    owned = row["origin"] == ORIGIN_OWNER and row["input_type"] == TYPE_CHAT and row["principal_id"]
    return _owner_key(row) if owned else None


def _body(request) -> str | None:
    return None if request.sensitive else request.text if request.body is None else request.body


def request_hash(request) -> str:
    """Holds only the length of a private text."""
    content = [len(request.text)] if request.sensitive else [_body(request), request.text]
    return json_digest([request.input_type, request.source_key, *content, request.principal_id, request.expected_binding,
                        bool(request.sensitive)])


def held_request_hash(request) -> str:
    return json_digest([request.input_type, request.source_key, request.text, request.principal_id])


def text_digest(text: str) -> str:
    """Stripped, because a client may trim what it submits."""
    return hashlib.sha256(text.strip().encode()).hexdigest()


def _metadata(request) -> str:
    metadata = dict(request.metadata)
    if request.origin == ORIGIN_OWNER and not request.sensitive:
        metadata["text_sha256"] = text_digest(request.text)
    return _dump(metadata)


def get_input(conn, input_id: str):
    return _one(conn, "SELECT * FROM native_inputs WHERE id=?", input_id)


def input_by_key(conn, agent_id: str, source_key: str):
    return _one(conn, "SELECT * FROM native_inputs WHERE agent_id=? AND source_key=? ORDER BY attempt DESC LIMIT 1", agent_id, source_key)


def input_by_message_uuid(conn, agent_id: str, message_uuid: str):
    return _one(conn, "SELECT * FROM native_inputs WHERE agent_id=? AND json_extract(evidence_json,'$.message_uuid')=? "
                "ORDER BY sequence DESC LIMIT 1", agent_id, message_uuid)


def held_input_by_key(conn, agent_id: str, source_key: str):
    return _one(conn, "SELECT * FROM native_held_inputs WHERE agent_id=? AND source_key=?", agent_id, source_key)


def insert_held_input(conn, compaction_id: str, request) -> dict:
    identity = new_id()
    sequence = conn.execute("SELECT COALESCE(MAX(sequence),0)+1 FROM native_held_inputs WHERE agent_id=?",
                            (request.agent_id,)).fetchone()[0]
    _insert(conn, "native_held_inputs", id=identity, agent_id=request.agent_id, principal_id=request.principal_id,
            compaction_id=compaction_id, source_key=request.source_key, request_hash=held_request_hash(request),
            body=_body(request), sensitive=int(bool(request.sensitive)), metadata_json=_metadata(request), sequence=sequence,
            state="held", created_at=utc_now())
    bump(conn, request.agent_id)
    return _one(conn, "SELECT * FROM native_held_inputs WHERE id=?", identity)


def settle_held_input(conn, held_id: str, state: str, reason: str | None = None, input_id: str | None = None) -> bool:
    done = conn.execute("UPDATE native_held_inputs SET state=?,reason=?,input_id=?,settled_at=? WHERE id=? AND state='held'",
                        (state, reason, input_id, utc_now(), held_id)).rowcount == 1
    if done:
        bump(conn, conn.execute("SELECT agent_id FROM native_held_inputs WHERE id=?", (held_id,)).fetchone()[0])
    return done


def held_inputs(conn, agent_id: str, limit: int = 30) -> list[dict]:
    """The newest ``limit`` held or undelivered ones, oldest first."""
    return _all(conn, "SELECT * FROM (SELECT * FROM native_held_inputs WHERE agent_id=? AND state IN ('held','undelivered') "
                "ORDER BY sequence DESC LIMIT ?) ORDER BY sequence", agent_id, limit)


def held_agents(conn) -> set[str]:
    return {row[0] for row in conn.execute("SELECT DISTINCT agent_id FROM native_held_inputs WHERE state='held'")}


def held_input_view(row: dict) -> dict:
    shown = "id", "sequence", "state", "reason", "body", "compaction_id", "created_at", "settled_at"
    return {**{name: row[name] for name in shown}, "kind": "held", "origin": ORIGIN_OWNER, "input_type": TYPE_CHAT,
            "idempotency_key": _owner_key(row)}


def insert_input(conn, session: dict, request, digest: str, *, state: str, marker: str | None = None, reason: str | None = None,
                 attempt: int = 1) -> dict:
    sequence = _advance(conn, request.agent_id, "input_sequence")
    identity, now = new_id(), utc_now()
    _insert(conn, "native_inputs", id=identity, agent_id=request.agent_id, session_id=session["id"], origin=request.origin,
            input_type=request.input_type, source_key=request.source_key, attempt=attempt, request_hash=digest,
            principal_id=request.principal_id, body=_body(request), sensitive=int(bool(request.sensitive)),
            steer=int(bool(request.steer)), marker=marker, metadata_json=_metadata(request), state=state, reason=reason,
            sequence=sequence, created_at=now, updated_at=now)
    _record_event(conn, identity, state, reason, {})
    bump(conn, request.agent_id)
    return get_input(conn, identity)


def _record_event(conn, input_id, state, reason, evidence) -> None:
    _insert(conn, "native_input_events", input_id=input_id, state=state, reason=_reason(reason), evidence_json=_dump(evidence),
            created_at=utc_now())


def settle_input(conn, input_id: str, state: str, reason: str | None, evidence: dict, allowed: tuple[str, ...]) -> bool:
    """A compare-and-set from one of the ``allowed`` states. ``submitted`` scrubs the text: the conversation then holds it."""
    now, scrub = utc_now(), ",body=NULL" if state == STATE_SUBMITTED else ""
    done = conn.execute(f"UPDATE native_inputs SET state=?,reason=?,evidence_json=?,updated_at=?,settled_at=?{scrub} "
                        f"WHERE id=? AND state IN ({_marks(allowed)})",
                        (state, _reason(reason), _dump(evidence), now, now if state in FINAL_STATES else None, input_id,
                         *allowed)).rowcount == 1
    if done:
        _record_event(conn, input_id, state, reason, evidence)
        agent, input_type = conn.execute("SELECT agent_id,input_type FROM native_inputs WHERE id=?", (input_id,)).fetchone()
        if state == STATE_SUBMITTED and input_type == TYPE_CHAT:
            conn.execute("UPDATE native_agent_counters SET user_sequence=user_sequence+1 WHERE agent_id=?", (agent,))
        bump(conn, agent)
    return done


def annotate_input(conn, input_id: str, reason: str, evidence_patch: dict) -> bool:
    """Only for a ``submitted`` input; False when it changed or already has this reason."""
    row = conn.execute("SELECT agent_id,state,reason,evidence_json FROM native_inputs WHERE id=?", (input_id,)).fetchone()
    if row is None or row["state"] != STATE_SUBMITTED or row["reason"] == reason[:200]:
        return False
    evidence = _dump({**json.loads(row["evidence_json"]), **evidence_patch})
    done = conn.execute("UPDATE native_inputs SET reason=?,evidence_json=?,updated_at=? WHERE id=? AND state=? AND evidence_json=?",
                        (reason[:200], evidence, utc_now(), input_id, STATE_SUBMITTED, row["evidence_json"])).rowcount == 1
    if done:
        _record_event(conn, input_id, STATE_SUBMITTED, reason, evidence_patch)
        bump(conn, row["agent_id"])
    return done


def sender_of(conn, agent_id: str, input_id: str | None, key: str | None) -> str | None:
    """The agent that really sent a message this agent's client recorded as its user's; ``None`` for the owner, and whenever
    no record says otherwise.

    An input names its sender (``principal_id``; its ``origin`` is the owner's for every input that is not a system notice).
    The brief that opens a session and the message that reopens one have no input: the service hands them to the host under
    a uuid derived from the request (``ManagedRuntime.first_message_uuid``, version 5), and a client gives what is typed into
    it a random one. They are from the session's manager. ``key`` is the uuid of the message's record. ``input_id`` was matched
    by the words, so it gives way to the input that was delivered as this very message."""
    sent = conn.execute("SELECT principal_id,json_extract(evidence_json,'$.message_uuid') AS uuid FROM native_inputs WHERE id=?",
                        (input_id,)).fetchone() if input_id else None
    if sent is not None and key and sent["uuid"] not in (None, key):
        sent = input_by_message_uuid(conn, agent_id, key) or sent
    if sent is None:
        session = conn.execute("SELECT manager_id FROM sessions WHERE id=?", (agent_id,)).fetchone()
        if session is None or not key:
            return None
        sent = input_by_message_uuid(conn, agent_id, key)
        if sent is None:
            return session["manager_id"] if derived_uuid(key) else None
    agent = conn.execute("SELECT id FROM principals WHERE id=? AND kind='agent'", (sent["principal_id"],)).fetchone()
    return agent["id"] if agent else None


def derived_uuid(key: str) -> bool:
    """Whether the service made this message uuid from the request (version 5); a client's own are random or time-ordered."""
    return len(key) == 36 and key[14] == "5"


def claim_input(conn, row: dict) -> bool:
    """From here the input is never typed again. Refused while an earlier one is ahead."""
    ahead = conn.execute("SELECT 1 FROM native_inputs WHERE agent_id=? AND state IN ('waiting','submitting') AND sequence<? LIMIT 1",
                         (row["agent_id"], row["sequence"])).fetchone()
    return not ahead and settle_input(conn, row["id"], STATE_SUBMITTING, "claimed", {}, (STATE_WAITING,))


_WAITING = "FROM native_inputs WHERE agent_id=? AND state='waiting'"


def waiting_inputs(conn, agent_id: str) -> list[dict]:
    return _all(conn, f"SELECT * {_WAITING} ORDER BY sequence", agent_id)


def waiting_input_count(conn, agent_id: str) -> int:
    return conn.execute(f"SELECT COUNT(*) {_WAITING}", (agent_id,)).fetchone()[0]


def has_waiting_inputs(conn, agent_id: str) -> bool:
    return bool(conn.execute(f"SELECT EXISTS(SELECT 1 {_WAITING})", (agent_id,)).fetchone()[0])


def owner_input_pending(conn, agent_id: str) -> bool:
    return conn.execute("SELECT 1 FROM native_inputs WHERE agent_id=? AND origin='owner' AND state IN ('waiting','submitting') LIMIT 1",
                        (agent_id,)).fetchone() is not None


def waiting_agents(conn) -> list[str]:
    return [row[0] for row in conn.execute("SELECT DISTINCT agent_id FROM native_inputs WHERE state='waiting' ORDER BY agent_id")]


def undeliver_waiting(conn, agent_id: str, reason: str) -> int:
    return sum(settle_input(conn, row["id"], STATE_UNDELIVERED, reason, {}, (STATE_WAITING,)) for row in waiting_inputs(conn, agent_id))


def recover_claimed(conn) -> int:
    return sum(settle_input(conn, row["id"], STATE_UNCERTAIN, "service_restarted", {}, (STATE_SUBMITTING,))
               for row in _all(conn, "SELECT * FROM native_inputs WHERE state='submitting'"))


def recent_inputs(conn, agent_id: str, limit: int = 30) -> list[dict]:
    """Newest first."""
    return _all(conn, "SELECT * FROM native_inputs WHERE agent_id=? ORDER BY sequence DESC LIMIT ?", agent_id, limit)


def conversation_markers(conn, agent_id: str, provider: str, conversation_id: str, markers,
                         transcript_path: str | tuple[str, ...] | None = None) -> dict[str, dict]:
    """The system inputs behind ``markers`` admitted for exactly this conversation; several paths name a relocated one."""
    wanted = sorted(set(filter(None, markers)))
    if not wanted:
        return {}
    paths = transcript_path if isinstance(transcript_path, tuple) else (transcript_path,)
    paths = tuple(dict.fromkeys(filter(None, paths)))
    source = f" OR s.transcript_path IN ({_marks(paths)})" if paths else ""
    found = _all(conn, "SELECT i.* FROM native_inputs i JOIN native_sessions s ON s.id=i.session_id "
                 "WHERE i.origin='system' AND i.agent_id=? AND s.agent_id=? AND s.provider=? AND s.conversation_id=? "
                 f"AND (s.transcript_path IS NULL{source}) AND i.marker IN ({_marks(wanted)})",
                 agent_id, agent_id, provider, conversation_id, *paths, *wanted)
    return {row["marker"]: row for row in found}


def input_events(conn, input_id: str) -> list[dict]:
    return _all(conn, "SELECT state,reason,evidence_json,created_at FROM native_input_events WHERE input_id=? ORDER BY id", input_id)


def input_view(row: dict, binding: dict | None) -> dict:
    """An uncertain Telegram input the archive confirmed is shown as submitted; ``transport_state`` keeps the stored state."""
    evidence, state = json.loads(row["evidence_json"]), row["state"]
    confirmed = (state == STATE_UNCERTAIN and row["input_type"] == TYPE_TELEGRAM and row["reason"] == "transcript_confirmed"
                 and evidence.get("native_input_observed") is True)
    shown = "id", "sequence", "origin", "input_type", "reason", "body", "session_id", "created_at", "settled_at"
    return {**{name: row[name] for name in shown}, "kind": "input", "state": STATE_SUBMITTED if confirmed else state,
            "transport_state": state, "binding": binding, "idempotency_key": chat_key(row), "evidence": evidence}


# ----- messages between agents

def sent_messages(conn, agent_id: str, message_ids) -> dict[str, dict]:
    """The recipient of each given message that this agent sent to an agent."""
    wanted, found = sorted(set(filter(None, message_ids))), {}
    for start in range(0, len(wanted), LOOKUP_CHUNK):
        chunk = wanted[start:start + LOOKUP_CHUNK]
        for row in _all(
                conn, "SELECT m.id,m.recipient_id,pr.display_name,ap.profile_json FROM agent_messages m "
                "JOIN principals pr ON pr.id=m.recipient_id AND pr.kind='agent' LEFT JOIN agent_profiles ap ON ap.agent_id=m.recipient_id "
                f"WHERE m.sender_id=? AND m.id IN ({_marks(chunk)})", agent_id, *chunk):
            found[row["id"]] = _recipient(row)
    return found


def agent_identity(conn, agent_id: str) -> dict | None:
    row = _one(conn, "SELECT pr.id AS recipient_id,pr.display_name,ap.profile_json FROM principals pr "
               "LEFT JOIN agent_profiles ap ON ap.agent_id=pr.id WHERE pr.id=? AND pr.kind='agent'", agent_id)
    return row and _recipient(row)


def _recipient(row: dict) -> dict:
    try:
        data = json.loads(row["profile_json"] or "{}")
    except ValueError:
        data = None
    data = data if isinstance(data, dict) else {}
    recipient = {"agent_id": row["recipient_id"], "display_name": data.get("display_name") or row["display_name"]}
    for part, name in ("role", "id"), ("presentation", "icon"):
        if isinstance(data.get(part), dict) and isinstance(data[part].get(name), str):
            recipient[part] = {name: data[part][name]}
    return recipient


# ----- replies, user turns and read boundaries

def insert_reply(conn, *, lineage: Lineage, kind: str, key: str, session_id: str | None, receipt_id: str, offset: int, length: int,
                 completed_at: str, preview: str, origin: str = ORIGIN_UNKNOWN, user_work: bool = False):
    """None when this reply is already stored."""
    identity = lineage.reply_id(kind, key)
    if conn.execute("SELECT 1 FROM native_replies WHERE id=?", (identity,)).fetchone():
        return None
    sequence = _advance(conn, lineage.agent_id, "completion_sequence", "work_sequence=work_sequence+1," if user_work else "")
    _insert(conn, "native_replies", id=identity, **vars(lineage), identity_kind=kind, identity_key=key, completion_sequence=sequence,
            session_id=session_id, receipt_id=receipt_id, raw_offset=offset, raw_length=length, completed_at=completed_at,
            indexed_at=utc_now(), preview=preview[:PREVIEW_CHARS], origin=origin, user_work=int(bool(user_work)))
    bump(conn, lineage.agent_id)
    return _one(conn, "SELECT * FROM native_replies WHERE id=?", identity)


def utc_stamp(moment) -> str:
    return moment.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def insert_owner_turn(conn, *, lineage: Lineage, kind: str, key: str, session_id: str | None, receipt_id: str, offset: int,
                      length: int, occurred_at: str, digest: str, chars: int):
    """None when the turn is already stored. It is matched to an unmatched input of the same text, the one delivered as this message
    before the oldest; an unmatched turn near a private input may be that input and is redacted."""
    identity = lineage.turn_id(kind, key)
    if conn.execute("SELECT 1 FROM native_owner_turns WHERE id=?", (identity,)).fetchone():
        return None
    delivered = ("FROM native_inputs i JOIN native_sessions s ON s.id=i.session_id WHERE i.agent_id=? AND s.provider=? "
                 "AND s.conversation_id=? AND i.origin='owner' AND i.state IN ('submitting','submitted','uncertain') AND i.created_at<=? ")
    scope = lineage.agent_id, lineage.provider, lineage.conversation_id, occurred_at
    source = conn.execute(f"SELECT i.id,i.input_type {delivered}AND i.sensitive=0 AND json_extract(i.metadata_json,'$.text_sha256')=? "
                          "AND NOT EXISTS (SELECT 1 FROM native_owner_turns t WHERE t.input_id=i.id) "
                          "ORDER BY COALESCE(json_extract(i.evidence_json,'$.message_uuid')=?,0) DESC,i.sequence LIMIT 1",
                          (*scope, digest, key)).fetchone()
    redacted = False
    if source is None:
        earliest = utc_stamp(aware_time(occurred_at) - timedelta(seconds=PRIVATE_MARGIN_SECONDS))
        redacted = conn.execute(f"SELECT 1 {delivered}AND i.sensitive=1 AND COALESCE(i.settled_at,i.updated_at)>=? LIMIT 1",
                                (*scope, earliest)).fetchone() is not None
    input_id, via = source or (None, "typed")
    _insert(conn, "native_owner_turns", id=identity, **vars(lineage), identity_kind=kind, identity_key=key, session_id=session_id,
            receipt_id=receipt_id, raw_offset=offset, raw_length=length, occurred_at=occurred_at, indexed_at=utc_now(),
            chars=0 if redacted else chars, input_id=input_id, via=via, redacted=int(redacted))
    return _one(conn, "SELECT * FROM native_owner_turns WHERE id=?", identity)


def reply_end_before(conn, session: dict, moment: str) -> int:
    """An archive offset; 0 without a reply."""
    return conn.execute(f"SELECT COALESCE(MAX(raw_offset+raw_length),0) FROM native_replies WHERE {_CONVERSATION} AND completed_at<?",
                        (session["agent_id"], session["provider"], session["conversation_id"], moment)).fetchone()[0]


def replies_at(conn, agent_id: str, provider: str, conversation_id: str, offsets) -> list[dict]:
    wanted = sorted(set(offsets))
    return _all(conn, f"SELECT * FROM native_replies WHERE {_CONVERSATION} AND raw_offset IN ({_marks(wanted)})",
                agent_id, provider, conversation_id, *wanted) if wanted else []


def last_read(conn, agent_id: str, principal_id: str) -> int:
    row = _one(conn, "SELECT last_read_sequence FROM native_reads WHERE agent_id=? AND principal_id=?", agent_id, principal_id)
    return row["last_read_sequence"] if row else 0


def mark_read(conn, agent_id: str, principal_id: str, sequence: int) -> int:
    if sequence and not _one(conn, "SELECT id FROM native_replies WHERE agent_id=? AND completion_sequence=?", agent_id, sequence):
        raise DomainError("invalid_read_boundary", "That is not a completed reply of this agent")
    current = last_read(conn, agent_id, principal_id)
    if sequence > current:
        conn.execute("INSERT INTO native_reads(agent_id,principal_id,last_read_sequence,updated_at) VALUES(?,?,?,?) "
                     "ON CONFLICT(agent_id,principal_id) DO UPDATE SET last_read_sequence=excluded.last_read_sequence,"
                     "updated_at=excluded.updated_at WHERE excluded.last_read_sequence>last_read_sequence",
                     (agent_id, principal_id, sequence, utc_now()))
        bump(conn, agent_id)
    return max(current, sequence)


def unread_replies(conn, principal_id: str) -> list[dict]:
    """At most one per operating agent: its newest."""
    found = conn.execute(
        "SELECT r.*,a.profile_json,a.name AS agent_name,a.status AS profile_status,"
        "pr.kind AS principal_kind,pr.active AS principal_active FROM native_replies r "
        "JOIN agent_profiles a ON a.agent_id=r.agent_id LEFT JOIN principals pr ON pr.id=a.agent_id "
        "LEFT JOIN native_reads n ON n.agent_id=r.agent_id AND n.principal_id=? "
        "WHERE a.status='active' AND r.completion_sequence>COALESCE(n.last_read_sequence,0) "
        "AND r.completion_sequence=(SELECT MAX(l.completion_sequence) FROM native_replies l WHERE l.agent_id=r.agent_id) "
        "ORDER BY r.completed_at,r.id", (principal_id,))
    return [_without_eligibility(row) for row in found if _operates(row)]
