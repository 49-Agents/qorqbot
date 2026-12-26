"""SQL for the native Chat metadata tables. Every function takes an open connection of a unit of work and never opens one.

The transaction owner (the backend, the arbiter or the Chat service) decides what is atomic; this module only states the
rows, the transitions and the counters once. Nothing here starts a process, reads a transcript or touches a terminal.
"""

from __future__ import annotations

from datetime import datetime, timedelta
import hashlib
import json
import threading

from qorqut_operations.contracts import DomainError, new_id, utc_now

from qorqut.agents.global_scope import global_profile_data

from .contracts import (FINAL_STATES, ORIGIN_OWNER, RUNTIME_PROVIDERS, STATE_SUBMITTED, STATE_SUBMITTING, STATE_UNCERTAIN,
                        STATE_UNDELIVERED, STATE_WAITING, SessionBinding, TYPE_CHAT)
from .projection import Lineage, ORIGIN_UNKNOWN

PAGE_LIMIT = 100
PREVIEW_CHARS = 180


def rows(cursor) -> list[dict]:
    return [dict(row) for row in cursor.fetchall()]


# ----- identity -------------------------------------------------------------------------------------------------------

# The eligibility facts read beside a profile row: the row's own status and its principal's kind and activity. They decide
# whether the identity operates and are never part of the returned profile.
ELIGIBILITY = ("profile_status", "principal_kind", "principal_active")
PROFILE_ROWS = ("SELECT p.agent_id,p.name,p.workspace,p.profile_json,p.revision,"
                "p.status AS profile_status,pr.kind AS principal_kind,pr.active AS principal_active "
                "FROM agent_profiles p LEFT JOIN principals pr ON pr.id=p.agent_id ")


def operating_global(row) -> bool:
    """Only an active supported global operates natively (``global_scope.global_profile_data``): an active agent principal
    whose profile row and stored profile are active, with a supported role. A malformed profile fails
    closed."""
    return global_profile_data({"status": row["profile_status"],
                                "kind": row["principal_kind"], "active": row["principal_active"],
                                "profile_json": row["profile_json"]}) is not None


def _profile(row, paths) -> dict:
    result = {key: value for key, value in dict(row).items() if key not in ELIGIBILITY}
    if paths is not None:
        from qorqut.composition.locations import agent_workspace_of
        # The registered identity selects the workspace; the stored column never does.
        result["workspace"] = str(agent_workspace_of(paths, result["agent_id"]))
    return result


def active_profile(conn, agent_id: str, paths=None, *, any_status: bool = False):
    """The active profile row of this exact supported global agent, or None. ``any_status`` also returns a retired or
    inactive profile, only for reading the conversations it captured while it was active; that reader
    authorizes it separately and never needs active credentials."""
    status = "" if any_status else " AND p.status='active'"
    row = conn.execute(PROFILE_ROWS + "WHERE p.agent_id=?" + status, (agent_id,)).fetchone()
    if not row or (not any_status and not operating_global(row)):
        return None
    return _profile(row, paths)


def observed_agents(conn, paths) -> list[dict]:
    """Active registered agents the backend observes: the supported global agents only."""
    found = conn.execute(PROFILE_ROWS + "WHERE p.status='active' ORDER BY p.agent_id")
    return [_profile(row, paths) for row in found if operating_global(row)]


def profile_runtime(profile) -> str | None:
    data = json.loads(profile["profile_json"])
    return data.get("runtime") if data.get("runtime") in RUNTIME_PROVIDERS else None


def profile_label(profile) -> str:
    data = json.loads(profile["profile_json"])
    return data.get("display_name") or data.get("name") or profile["name"]


# ----- counters and the visible-change revision -----------------------------------------------------------------------

def ensure_counters(conn, agent_id: str):
    conn.execute("INSERT OR IGNORE INTO native_agent_counters(agent_id,updated_at) VALUES(?,?)", (agent_id, utc_now()))
    return conn.execute("SELECT * FROM native_agent_counters WHERE agent_id=?", (agent_id,)).fetchone()


def counters(conn, agent_id: str) -> dict:
    row = conn.execute("SELECT * FROM native_agent_counters WHERE agent_id=?", (agent_id,)).fetchone()
    return dict(row) if row else {"agent_id": agent_id, "session_generation": 0, "completion_sequence": 0, "input_sequence": 0,
                                  "work_sequence": 0, "user_sequence": 0, "revision": 0}


# The agents whose counter this thread advanced since its last commit notice. A unit runs and commits on one thread, so the
# notice that follows the commit (``stream_wake``) finds here whose Chat streams have something to read. A unit that rolled
# back leaves its agents for the thread's next commit: one read that finds nothing.
_BUMPED = threading.local()


def take_bumped() -> set:
    """The agents this thread advanced since it last asked, and forget them."""
    agents = getattr(_BUMPED, "agents", None)
    _BUMPED.agents = set()
    return agents or set()


def bump(conn, agent_id: str) -> int:
    """Advance the agent's visible-change counter (the Chat stream position); every change a viewer can see calls this."""
    ensure_counters(conn, agent_id)
    agents = getattr(_BUMPED, "agents", None)
    if agents is None:
        agents = _BUMPED.agents = set()
    agents.add(agent_id)
    return conn.execute("UPDATE native_agent_counters SET revision=revision+1,updated_at=? WHERE agent_id=? RETURNING revision",
                        (utc_now(), agent_id)).fetchone()[0]


def revision(conn, agent_id: str) -> int:
    row = conn.execute("SELECT revision FROM native_agent_counters WHERE agent_id=?", (agent_id,)).fetchone()
    return row[0] if row else 0


# ----- session bindings -----------------------------------------------------------------------------------------------

def binding_of(row) -> SessionBinding:
    return SessionBinding(id=row["id"], agent_id=row["agent_id"], provider=row["provider"], conversation_id=row["conversation_id"],
                          generation=row["generation"], transport=row["transport"], process_pid=row["process_pid"],
                          process_started=row["process_started"], owner=row["owner"], transcript_path=row["transcript_path"])


def get_session(conn, session_id: str):
    row = conn.execute("SELECT * FROM native_sessions WHERE id=?", (session_id,)).fetchone()
    return dict(row) if row else None


def public_bindings(conn, session_ids) -> dict[str, dict]:
    """The public binding of each given session, ended or not. A binding row is never deleted and an input names its session
    by an immutable foreign key, so an old input keeps resolving to the binding it was admitted for."""
    wanted = sorted({session for session in session_ids if session})
    if not wanted:
        return {}
    found = rows(conn.execute("SELECT * FROM native_sessions WHERE id IN (" + ",".join("?" * len(wanted)) + ")", wanted))
    return {row["id"]: binding_of(row).public() for row in found}


def latest_session(conn, agent_id: str):
    row = conn.execute("SELECT * FROM native_sessions WHERE agent_id=? ORDER BY generation DESC LIMIT 1", (agent_id,)).fetchone()
    return dict(row) if row else None


def live_session(conn, agent_id: str):
    """The agent's open binding: its newest one while it has not ended."""
    row = latest_session(conn, agent_id)
    return row if row and row["ended_at"] is None else None


def open_sessions(conn) -> list[dict]:
    return rows(conn.execute("SELECT * FROM native_sessions WHERE ended_at IS NULL ORDER BY agent_id"))


def unfinalized_sessions(conn) -> list[dict]:
    return rows(conn.execute("SELECT * FROM native_sessions WHERE ended_at IS NOT NULL AND final_captured_at IS NULL "
                             "ORDER BY agent_id,generation"))


def same_session(row, observation) -> bool:
    """Whether a saved binding is the observed one: same conversation and the same process (and, for Codex, thread writer).
    The transcript path is capture metadata, not identity: it may appear after the binding is made."""
    return (row["provider"] == observation.provider and row["conversation_id"] == observation.conversation_id
            and row["process_pid"] == observation.pid and row["process_started"] == observation.started
            and row["transport"] == observation.transport and row["owner"] == observation.owner)


def attach_transcript(conn, session: dict, path: str) -> None:
    """Record the transcript path of a binding that was first observed without one (capture became visible later)."""
    if session["transcript_path"] is None and path:
        conn.execute("UPDATE native_sessions SET transcript_path=? WHERE id=? AND transcript_path IS NULL", (path, session["id"]))


def create_session(conn, observation, now: str) -> dict:
    """A new binding for an observed conversation/process: the agent's generation advances by one."""
    ensure_counters(conn, observation.agent_id)
    generation = conn.execute("UPDATE native_agent_counters SET session_generation=session_generation+1,updated_at=? "
                              "WHERE agent_id=? RETURNING session_generation", (now, observation.agent_id)).fetchone()[0]
    identity = new_id()
    conn.execute("INSERT INTO native_sessions(id,agent_id,provider,conversation_id,generation,transport,process_pid,process_started,"
                 "owner,transcript_path,observed_at,verified_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                 (identity, observation.agent_id, observation.provider, observation.conversation_id, generation,
                  observation.transport, observation.pid, observation.started, observation.owner, observation.transcript_path,
                  now, now))
    bump(conn, observation.agent_id)
    return get_session(conn, identity)


def touch_session(conn, session_id: str, now: str) -> None:
    conn.execute("UPDATE native_sessions SET verified_at=? WHERE id=? AND ended_at IS NULL", (now, session_id))


def end_session(conn, session_id: str, reason: str, now: str) -> bool:
    """Close a binding and settle its inputs. An input claimed but not settled may have been typed, so it becomes uncertain and
    is never replayed. Nothing that was waiting was typed: an owner Chat message keeps waiting for the agent's next session,
    except ``/exit`` (it asked for this end); every other input was meant for this session and becomes undelivered. The Chat
    message this session was opened with was given to its process directly, before it waited here: it is uncertain too."""
    row = get_session(conn, session_id)
    if row is None or row["ended_at"] is not None:
        return False
    conn.execute("UPDATE native_sessions SET ended_at=?,end_reason=? WHERE id=? AND ended_at IS NULL", (now, reason[:120], session_id))
    for item in rows(conn.execute("SELECT * FROM native_inputs WHERE session_id=? AND state IN ('waiting','submitting') ORDER BY sequence",
                                  (session_id,))):
        if item["state"] == STATE_WAITING and json.loads(item["metadata_json"]).get("opened_session"):
            settle_input(conn, item["id"], STATE_SUBMITTING, "claimed", {}, (STATE_WAITING,))
        elif item["state"] == STATE_WAITING:
            if item["input_type"] != TYPE_CHAT or (item["body"] or "").strip() == "/exit":
                settle_input(conn, item["id"], STATE_UNDELIVERED, "session_ended", {"session_end": reason[:120]}, (STATE_WAITING,))
            continue
        settle_input(conn, item["id"], STATE_UNCERTAIN, "session_ended_during_submit", {"session_end": reason[:120]},
                     (STATE_SUBMITTING,))
    bump(conn, row["agent_id"])
    return True


def mark_final_captured(conn, session_id: str, now: str) -> None:
    conn.execute("UPDATE native_sessions SET final_captured_at=? WHERE id=? AND final_captured_at IS NULL", (now, session_id))


# ----- capture cursors ------------------------------------------------------------------------------------------------

def get_capture(conn, agent_id: str, provider: str, conversation_id: str):
    row = conn.execute("SELECT * FROM native_captures WHERE agent_id=? AND provider=? AND conversation_id=?",
                       (agent_id, provider, conversation_id)).fetchone()
    return dict(row) if row else None


def ensure_capture(conn, session: dict) -> dict:
    now = utc_now()
    conn.execute("INSERT OR IGNORE INTO native_captures(agent_id,provider,conversation_id,transcript_path,session_id,created_at,updated_at) "
                 "VALUES(?,?,?,?,?,?,?)", (session["agent_id"], session["provider"], session["conversation_id"],
                                           session["transcript_path"], session["id"], now, now))
    return get_capture(conn, session["agent_id"], session["provider"], session["conversation_id"])


def capture_changes(capture: dict, **values) -> dict:
    """The part of ``values`` that is not already the stored state of ``capture``. The cursor state is compared as data, not as
    text, so a re-serialisation of the same state is no change. Nothing is written here."""
    changed = {}
    for name, value in values.items():
        if name == "index_state_json":
            try:
                same = json.loads(capture[name]) == json.loads(value)
            except ValueError:
                same = False
        else:
            same = capture[name] == value
        if not same:
            changed[name] = value
    return changed


def update_capture(conn, capture: dict, **values) -> None:
    values["updated_at"] = utc_now()
    names = list(values)
    conn.execute("UPDATE native_captures SET " + ",".join(f"{name}=?" for name in names)
                 + " WHERE agent_id=? AND provider=? AND conversation_id=?",
                 [values[name] for name in names] + [capture["agent_id"], capture["provider"], capture["conversation_id"]])


def agent_captures(conn, agent_id: str) -> list[dict]:
    return rows(conn.execute("SELECT * FROM native_captures WHERE agent_id=? ORDER BY created_at,conversation_id", (agent_id,)))


# ----- inputs ---------------------------------------------------------------------------------------------------------

def chat_source_key(principal_id: str, key: str) -> str:
    """The source key of an owner Chat input: the owner's own idempotency key, scoped to the owner."""
    return f"chat:{principal_id}:{key}"


def chat_key(row: dict) -> str | None:
    """The idempotency key the owner sent with a Chat input, or ``None`` for every other producer: their source keys (Telegram
    updates, inbox episodes, relay ids) are internal and are never shown."""
    if row["origin"] != ORIGIN_OWNER or row["input_type"] != TYPE_CHAT or not row["principal_id"]:
        return None
    prefix = chat_source_key(row["principal_id"], "")
    return row["source_key"][len(prefix):] if row["source_key"].startswith(prefix) else None


def request_hash(request) -> str:
    """What makes a repeated source key the same request: type, content and the explicit session pin, never the time. A private
    payload is represented by its length only, so nothing derived from its text is stored."""
    content = [len(request.text)] if request.sensitive else [request.body if request.body is not None else request.text, request.text]
    value = [request.input_type, request.source_key, *content, request.principal_id, request.expected_binding,
             bool(request.sensitive)]
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def get_input(conn, input_id: str):
    row = conn.execute("SELECT * FROM native_inputs WHERE id=?", (input_id,)).fetchone()
    return dict(row) if row else None


def input_by_key(conn, agent_id: str, source_key: str):
    """The newest attempt for a source key (an attempt that never typed anything may be followed by another)."""
    row = conn.execute("SELECT * FROM native_inputs WHERE agent_id=? AND source_key=? ORDER BY attempt DESC LIMIT 1",
                       (agent_id, source_key)).fetchone()
    return dict(row) if row else None


def held_request_hash(request) -> str:
    """The held Chat identity ignores a conversation pin: it is the owner, key and exact text that may later be released."""
    value = [request.input_type, request.source_key, request.text, request.principal_id]
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def held_input_by_key(conn, agent_id: str, source_key: str):
    row = conn.execute("SELECT * FROM native_held_inputs WHERE agent_id=? AND source_key=?", (agent_id, source_key)).fetchone()
    return dict(row) if row else None


def insert_held_input(conn, compaction_id: str, request) -> dict:
    """Keep one owner Chat request off every native conversation while its compaction row is waiting."""
    identity, now = new_id(), utc_now()
    sequence = conn.execute("SELECT COALESCE(MAX(sequence),0)+1 FROM native_held_inputs WHERE agent_id=?",
                            (request.agent_id,)).fetchone()[0]
    body = None if request.sensitive else (request.body if request.body is not None else request.text)
    metadata = _input_metadata(request)
    conn.execute("INSERT INTO native_held_inputs(id,agent_id,principal_id,compaction_id,source_key,request_hash,body,sensitive,"
                 "metadata_json,sequence,state,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,'held',?)",
                 (identity, request.agent_id, request.principal_id, compaction_id, request.source_key, held_request_hash(request),
                  body, 1 if request.sensitive else 0,
                  json.dumps(metadata, separators=(",", ":"), sort_keys=True), sequence, now))
    bump(conn, request.agent_id)
    return dict(conn.execute("SELECT * FROM native_held_inputs WHERE id=?", (identity,)).fetchone())


def settle_held_input(conn, held_id: str, state: str, reason: str | None = None, input_id: str | None = None) -> bool:
    """Settle one held request once. ``released`` names the ordinary native input admitted for its fresh session."""
    now = utc_now()
    done = conn.execute("UPDATE native_held_inputs SET state=?,reason=?,input_id=?,settled_at=? "
                        "WHERE id=? AND state='held'",
                        (state, reason, input_id, now, held_id)).rowcount == 1
    if done:
        row = conn.execute("SELECT agent_id FROM native_held_inputs WHERE id=?", (held_id,)).fetchone()
        bump(conn, row[0])
    return done


def held_inputs(conn, agent_id: str, limit: int = 30) -> list[dict]:
    """The newest held or undelivered receipts, displayed in their original send order."""
    return rows(conn.execute("SELECT * FROM (SELECT * FROM native_held_inputs WHERE agent_id=? "
                             "AND state IN ('held','undelivered') ORDER BY sequence DESC LIMIT ?) ORDER BY sequence",
                             (agent_id, limit)))


def held_agents(conn) -> set[str]:
    return {row[0] for row in conn.execute("SELECT DISTINCT agent_id FROM native_held_inputs WHERE state='held'")}


def held_input_view(row: dict) -> dict:
    prefix = chat_source_key(row["principal_id"], "")
    key = row["source_key"][len(prefix):] if row["source_key"].startswith(prefix) else None
    return {"id": row["id"], "kind": "held", "sequence": row["sequence"], "origin": ORIGIN_OWNER,
            "input_type": TYPE_CHAT, "state": row["state"], "reason": row["reason"], "body": row["body"],
            "idempotency_key": key, "compaction_id": row["compaction_id"], "created_at": row["created_at"],
            "settled_at": row["settled_at"]}


def text_digest(text: str) -> str:
    """The identity of one typed text. It lets a native user turn be matched to the input that typed it after the input's
    own text is scrubbed. Surrounding whitespace is left out: a client may trim what it submits."""
    return hashlib.sha256(text.strip().encode()).hexdigest()


def _input_metadata(request) -> dict:
    """The producer's metadata plus, for an owner input that is not private, the digest of the text that will be typed. A
    private payload keeps the rule of ``request_hash``: nothing derived from its text is stored."""
    metadata = dict(request.metadata)
    if request.origin == ORIGIN_OWNER and not request.sensitive:
        metadata["text_sha256"] = text_digest(request.text)
    return metadata


def insert_input(conn, session: dict, request, digest: str, *, state: str, marker: str | None = None, reason: str | None = None,
                 attempt: int = 1) -> dict:
    ensure_counters(conn, request.agent_id)
    sequence = conn.execute("UPDATE native_agent_counters SET input_sequence=input_sequence+1,updated_at=? WHERE agent_id=? "
                            "RETURNING input_sequence", (utc_now(), request.agent_id)).fetchone()[0]
    identity, now = new_id(), utc_now()
    body = None if request.sensitive else (request.body if request.body is not None else request.text)
    conn.execute("INSERT INTO native_inputs(id,agent_id,session_id,origin,input_type,source_key,attempt,request_hash,principal_id,body,"
                 "sensitive,steer,marker,metadata_json,state,reason,sequence,created_at,updated_at) "
                 "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                 (identity, request.agent_id, session["id"], request.origin, request.input_type, request.source_key, attempt, digest,
                  request.principal_id, body, 1 if request.sensitive else 0, 1 if request.steer else 0, marker,
                  json.dumps(_input_metadata(request), separators=(",", ":"), sort_keys=True), state, reason, sequence, now, now))
    record_input_event(conn, identity, state, reason, {})
    bump(conn, request.agent_id)
    return get_input(conn, identity)


def record_input_event(conn, input_id: str, state: str, reason: str | None, evidence: dict) -> None:
    conn.execute("INSERT INTO native_input_events(input_id,state,reason,evidence_json,created_at) VALUES(?,?,?,?,?)",
                 (input_id, state, (reason or "")[:200] or None, json.dumps(evidence, separators=(",", ":"), sort_keys=True), utc_now()))


def settle_input(conn, input_id: str, state: str, reason: str | None, evidence: dict, allowed: tuple[str, ...]) -> bool:
    """Move one input to ``state`` only from a state in ``allowed`` (a compare-and-set); a final delivery scrubs its text,
    because from then on the native conversation is the only copy of what was said."""
    now = utc_now()
    scrub = ", body=NULL" if state == STATE_SUBMITTED else ""
    done = conn.execute("UPDATE native_inputs SET state=?,reason=?,evidence_json=?,updated_at=?,settled_at=?" + scrub
                        + " WHERE id=? AND state IN (" + ",".join("?" * len(allowed)) + ")",
                        (state, (reason or "")[:200] or None, json.dumps(evidence, separators=(",", ":"), sort_keys=True), now,
                         now if state in FINAL_STATES else None, input_id, *allowed)).rowcount == 1
    if done:
        record_input_event(conn, input_id, state, reason, evidence)
        agent, input_type = conn.execute("SELECT agent_id,input_type FROM native_inputs WHERE id=?", (input_id,)).fetchone()
        if state == STATE_SUBMITTED and input_type == TYPE_CHAT:
            # A direct Chat input the transport positively delivered: the inbox nudge's user-work checkpoint counter.
            conn.execute("UPDATE native_agent_counters SET user_sequence=user_sequence+1 WHERE agent_id=?", (agent,))
        bump(conn, agent)
    return done


def annotate_input(conn, input_id: str, reason: str, evidence_patch: dict) -> bool:
    """Record a fact about an input that is already ``submitted`` without settling it again: the reason and one evidence key are
    set, one input event is written and the visible-change counter advances. The state stays ``submitted`` and the text
    stays scrubbed; unlike ``settle_input`` this counts no user turn a second time. A compare-and-set on the state and the
    evidence read: ``False`` when the input is not ``submitted``, already carries this reason, or changed meanwhile."""
    row = conn.execute("SELECT agent_id,state,reason,evidence_json FROM native_inputs WHERE id=?", (input_id,)).fetchone()
    if row is None or row["state"] != STATE_SUBMITTED or row["reason"] == reason[:200]:
        return False
    evidence = {**json.loads(row["evidence_json"]), **evidence_patch}
    done = conn.execute("UPDATE native_inputs SET reason=?,evidence_json=?,updated_at=? WHERE id=? AND state=? AND evidence_json=?",
                        (reason[:200], json.dumps(evidence, separators=(",", ":"), sort_keys=True), utc_now(), input_id,
                         STATE_SUBMITTED, row["evidence_json"])).rowcount == 1
    if done:
        record_input_event(conn, input_id, STATE_SUBMITTED, reason, dict(evidence_patch))
        bump(conn, row["agent_id"])
    return done


def input_by_message_uuid(conn, agent_id: str, message_uuid: str):
    """The agent's input a managed adapter delivered as this message uuid (the receipt's ``message_uuid``), or ``None``."""
    row = conn.execute("SELECT * FROM native_inputs WHERE agent_id=? AND json_extract(evidence_json,'$.message_uuid')=? "
                       "ORDER BY sequence DESC LIMIT 1", (agent_id, message_uuid)).fetchone()
    return dict(row) if row else None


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
    """The durable crash boundary: waiting to submitting, only while no earlier waiting input of the agent is ahead of it.
    From here this code never types the input again."""
    ahead = conn.execute("SELECT 1 FROM native_inputs WHERE agent_id=? AND state IN ('waiting','submitting') AND sequence<? LIMIT 1",
                         (row["agent_id"], row["sequence"])).fetchone()
    if ahead:
        return False
    return settle_input(conn, row["id"], STATE_SUBMITTING, "claimed", {}, (STATE_WAITING,))


def waiting_inputs(conn, agent_id: str) -> list[dict]:
    return rows(conn.execute("SELECT * FROM native_inputs WHERE agent_id=? AND state='waiting' ORDER BY sequence", (agent_id,)))


def waiting_input_count(conn, agent_id: str) -> int:
    return conn.execute("SELECT COUNT(*) FROM native_inputs WHERE agent_id=? AND state='waiting'", (agent_id,)).fetchone()[0]


def has_waiting_inputs(conn, agent_id: str) -> bool:
    return bool(conn.execute("SELECT EXISTS(SELECT 1 FROM native_inputs WHERE agent_id=? AND state='waiting')", (agent_id,)).fetchone()[0])


def owner_input_pending(conn, agent_id: str) -> bool:
    """Whether a message of the owner to this agent may still get its turn: waiting to be typed, or being typed now."""
    return conn.execute("SELECT 1 FROM native_inputs WHERE agent_id=? AND origin=? AND state IN (?,?) LIMIT 1",
                        (agent_id, ORIGIN_OWNER, STATE_WAITING, STATE_SUBMITTING)).fetchone() is not None


def waiting_agents(conn) -> list[str]:
    """Every agent with a waiting input, whether or not the backend observes it."""
    return [row[0] for row in conn.execute("SELECT DISTINCT agent_id FROM native_inputs WHERE state='waiting' ORDER BY agent_id")]


def undeliver_waiting(conn, agent_id: str, reason: str) -> int:
    """Settle this agent's waiting inputs as undelivered: none was typed. Only ``waiting`` rows move (a compare-and-set); the
    input's identity, session, source, type, body and attribution are kept."""
    return sum(settle_input(conn, row["id"], STATE_UNDELIVERED, reason, {}, (STATE_WAITING,)) for row in waiting_inputs(conn, agent_id))


def recover_claimed(conn) -> int:
    """After a restart a claimed input may have been typed: it becomes uncertain and is never retyped."""
    count = 0
    for row in rows(conn.execute("SELECT * FROM native_inputs WHERE state='submitting'")):
        count += settle_input(conn, row["id"], STATE_UNCERTAIN, "service_restarted", {}, (STATE_SUBMITTING,))
    return count


def recent_inputs(conn, agent_id: str, limit: int = 30) -> list[dict]:
    """The agent's latest ``limit`` inputs, newest first (descending sequence)."""
    return rows(conn.execute("SELECT * FROM native_inputs WHERE agent_id=? ORDER BY sequence DESC LIMIT ?", (agent_id, limit)))


def conversation_markers(conn, agent_id: str, provider: str, conversation_id: str, markers,
                         transcript_path: str | tuple[str, ...] | None = None) -> dict[str, dict]:
    """The system inputs, among the given marker ids, that were admitted for exactly this agent's conversation. The lookup is
    bounded by the markers a page actually shows (a unique index), never by how many inputs came later, and an input admitted
    for another conversation, agent or provider is not found: a marker copied there proves nothing. A binding that names a
    transcript source must name this conversation's source. After a verified archive relocation, Chat also supplies the
    original capture path so historical system messages retain their provenance."""
    wanted = sorted({marker for marker in markers if marker})
    if not wanted:
        return {}
    paths = transcript_path if isinstance(transcript_path, tuple) else (transcript_path,)
    paths = tuple(dict.fromkeys(path for path in paths if path))
    path_clause = "s.transcript_path IS NULL"
    if paths:
        path_clause += " OR s.transcript_path IN (" + ",".join("?" * len(paths)) + ")"
    found = rows(conn.execute(
        "SELECT i.* FROM native_inputs i JOIN native_sessions s ON s.id=i.session_id "
        "WHERE i.origin='system' AND i.agent_id=? AND s.agent_id=? AND s.provider=? AND s.conversation_id=? "
        "AND (" + path_clause + ") AND i.marker IN (" + ",".join("?" * len(wanted)) + ")",
        (agent_id, agent_id, provider, conversation_id, *paths, *wanted)))
    return {row["marker"]: row for row in found}


def input_events(conn, input_id: str) -> list[dict]:
    return rows(conn.execute("SELECT state,reason,evidence_json,created_at FROM native_input_events WHERE input_id=? ORDER BY id",
                             (input_id,)))


def input_view(row: dict, binding: dict | None) -> dict:
    """One input as the owner sees it: a delivery receipt, never a second transcript. ``binding`` is the public binding of the
    session it was admitted for (see :func:`public_bindings`), kept after that session ends. Text is present only while the
    native conversation does not yet hold it; the idempotency key only for the owner's own Chat inputs."""
    evidence = json.loads(row["evidence_json"])
    # Preserve the immutable transport outcome; later archive evidence proves arrival for Chat.
    confirmed = (row["state"] == STATE_UNCERTAIN and row["input_type"] == "telegram"
                 and row["reason"] == "transcript_confirmed" and evidence.get("native_input_observed") is True)
    return {"id": row["id"], "kind": "input", "sequence": row["sequence"], "origin": row["origin"], "input_type": row["input_type"],
            "state": STATE_SUBMITTED if confirmed else row["state"], "transport_state": row["state"], "reason": row["reason"], "body": row["body"], "session_id": row["session_id"],
            "binding": binding, "idempotency_key": chat_key(row),
            "evidence": evidence, "created_at": row["created_at"], "settled_at": row["settled_at"]}


# ----- outgoing agent messages ----------------------------------------------------------------------------------------

LOOKUP_CHUNK = 500


def sent_messages(conn, agent_id: str, message_ids) -> dict[str, dict]:
    """The agent-to-agent messages, among the given IDs, that this exact agent originally sent, each with its recipient as the
    Chat marker shows it. The original sender and recipient are used, never the current routing participants; a message to a
    human is not one, and no body is read. The recipient's minimal presentation comes from its stored profile, historical or
    not; a missing profile leaves the principal's display name alone."""
    wanted = sorted({identity for identity in message_ids if identity})
    found = {}
    for start in range(0, len(wanted), LOOKUP_CHUNK):
        chunk = wanted[start:start + LOOKUP_CHUNK]
        for row in rows(conn.execute(
                "SELECT m.id,m.recipient_id,pr.display_name,ap.profile_json FROM agent_messages m "
                "JOIN principals pr ON pr.id=m.recipient_id AND pr.kind='agent' "
                "LEFT JOIN agent_profiles ap ON ap.agent_id=m.recipient_id "
                "WHERE m.sender_id=? AND m.id IN (" + ",".join("?" * len(chunk)) + ")", (agent_id, *chunk))):
            found[row["id"]] = _recipient(row)
    return found


def agent_identity(conn, agent_id: str) -> dict | None:
    """One registered agent as Chat names it in an outgoing-message marker (the same ``_recipient`` projection): its current
    display name, role id and safe presentation, or ``None`` when no agent is registered under that identity."""
    row = conn.execute("SELECT pr.id AS recipient_id,pr.display_name,ap.profile_json FROM principals pr "
                       "LEFT JOIN agent_profiles ap ON ap.agent_id=pr.id WHERE pr.id=? AND pr.kind='agent'", (agent_id,)).fetchone()
    return _recipient(dict(row)) if row else None


def _recipient(row: dict) -> dict:
    try:
        data = json.loads(row["profile_json"]) if row["profile_json"] else {}
    except ValueError:
        data = {}
    data = data if isinstance(data, dict) else {}
    recipient = {"agent_id": row["recipient_id"], "display_name": data.get("display_name") or row["display_name"]}
    role = data.get("role")
    if isinstance(role, dict) and isinstance(role.get("id"), str):
        recipient["role"] = {"id": role["id"]}
    presentation = data.get("presentation")
    if isinstance(presentation, dict) and isinstance(presentation.get("icon"), str):
        recipient["presentation"] = {"icon": presentation["icon"]}
    return recipient


# ----- reply completions ----------------------------------------------------------------------------------------------

def insert_reply(conn, *, lineage: Lineage, kind: str, key: str, session_id: str | None, receipt_id: str, offset: int, length: int,
                 completed_at: str, preview: str, origin: str = ORIGIN_UNKNOWN, user_work: bool = False):
    """One completion per logical reply of one conversation lineage. Returns the row, or ``None`` when that reply is already
    completed. The same native id or raw offset in another conversation is a different reply. ``origin`` is who started the turn;
    ``user_work`` is whether any genuine, non-notice user input took part in it, and only that advances the agent's work counter:
    a reply to a nudge the owner then steered is work, a nudge's or another system input's own reply never is."""
    identity = lineage.reply_id(kind, key)
    if conn.execute("SELECT 1 FROM native_replies WHERE id=?", (identity,)).fetchone():
        return None
    ensure_counters(conn, lineage.agent_id)
    sequence = conn.execute("UPDATE native_agent_counters SET completion_sequence=completion_sequence+1,work_sequence=work_sequence+?,"
                            "updated_at=? WHERE agent_id=? RETURNING completion_sequence",
                            (1 if user_work else 0, utc_now(), lineage.agent_id)).fetchone()[0]
    conn.execute("INSERT INTO native_replies(id,agent_id,provider,conversation_id,archive_id,identity_kind,identity_key,"
                 "completion_sequence,session_id,receipt_id,raw_offset,raw_length,completed_at,indexed_at,preview,origin,user_work) "
                 "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                 (identity, lineage.agent_id, lineage.provider, lineage.conversation_id, lineage.archive_id, kind, key, sequence,
                  session_id, receipt_id, offset, length, completed_at, utc_now(), preview[:PREVIEW_CHARS], origin,
                  1 if user_work else 0))
    bump(conn, lineage.agent_id)
    return dict(conn.execute("SELECT * FROM native_replies WHERE id=?", (identity,)).fetchone())


# ----- native user turns ----------------------------------------------------------------------------------------------

# How long after a private input settled a turn it cannot be told apart from is still withheld.
PRIVATE_MARGIN_SECONDS = 120
_DELIVERED = (STATE_SUBMITTING, STATE_SUBMITTED, STATE_UNCERTAIN)
_CONVERSATION_INPUTS = ("FROM native_inputs i JOIN native_sessions s ON s.id=i.session_id WHERE i.agent_id=? AND s.provider=? "
                        "AND s.conversation_id=? AND i.origin='owner' AND i.state IN (?,?,?) AND i.created_at<=? ")


def insert_owner_turn(conn, *, lineage: Lineage, kind: str, key: str, session_id: str | None, receipt_id: str, offset: int,
                      length: int, occurred_at: str, digest: str, chars: int):
    """One pointer per native user turn of one conversation lineage: where the turn's record starts in the archive payload and
    when it was written. Returns the row, or ``None`` when that turn is already indexed. The text is never stored.

    ``via`` is the type of the delivered owner input that typed this exact text into this conversation (the one delivered
    as this message, else the oldest one not yet matched), or ``typed`` when there is none: text entered in the agent's own
    terminal, or an input whose typed form differed.
    A turn with no match that falls while a private input was being delivered may be that input, whose text must never be read
    back, so it is stored ``redacted`` and without its length."""
    identity = lineage.turn_id(kind, key)
    if conn.execute("SELECT 1 FROM native_owner_turns WHERE id=?", (identity,)).fetchone():
        return None
    scope = (lineage.agent_id, lineage.provider, lineage.conversation_id, *_DELIVERED, occurred_at)
    source = conn.execute(
        "SELECT i.id,i.input_type " + _CONVERSATION_INPUTS + "AND i.sensitive=0 AND json_extract(i.metadata_json,'$.text_sha256')=? "
        "AND NOT EXISTS (SELECT 1 FROM native_owner_turns t WHERE t.input_id=i.id) "
        "ORDER BY COALESCE(json_extract(i.evidence_json,'$.message_uuid')=?,0) DESC,i.sequence LIMIT 1",
        (*scope, digest, key)).fetchone()
    redacted = False
    if source is None:
        earliest = (_moment(occurred_at) - timedelta(seconds=PRIVATE_MARGIN_SECONDS)).isoformat(timespec="microseconds").replace("+00:00", "Z")
        redacted = conn.execute("SELECT 1 " + _CONVERSATION_INPUTS + "AND i.sensitive=1 AND COALESCE(i.settled_at,i.updated_at)>=? LIMIT 1",
                                (*scope, earliest)).fetchone() is not None
    conn.execute("INSERT INTO native_owner_turns(id,agent_id,provider,conversation_id,archive_id,identity_kind,identity_key,session_id,"
                 "receipt_id,raw_offset,raw_length,occurred_at,indexed_at,chars,input_id,via,redacted) "
                 "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                 (identity, lineage.agent_id, lineage.provider, lineage.conversation_id, lineage.archive_id, kind, key, session_id,
                  receipt_id, offset, length, occurred_at, utc_now(), 0 if redacted else chars, source["id"] if source else None,
                  source["input_type"] if source else "typed", 1 if redacted else 0))
    return dict(conn.execute("SELECT * FROM native_owner_turns WHERE id=?", (identity,)).fetchone())


def _moment(stamp: str) -> datetime:
    return datetime.fromisoformat(stamp.replace("Z", "+00:00"))


def reply_by_sequence(conn, agent_id: str, sequence: int):
    row = conn.execute("SELECT * FROM native_replies WHERE agent_id=? AND completion_sequence=?", (agent_id, sequence)).fetchone()
    return dict(row) if row else None


def reply_end_before(conn, session: dict, moment: str) -> int:
    """Where the conversation's last indexed reply before ``moment`` ends in its archive (0 when there is none): a record
    boundary that everything written since lies behind."""
    return conn.execute("SELECT COALESCE(MAX(raw_offset+raw_length),0) FROM native_replies WHERE agent_id=? AND provider=? "
                        "AND conversation_id=? AND completed_at<?",
                        (session["agent_id"], session["provider"], session["conversation_id"], moment)).fetchone()[0]


def replies_at(conn, agent_id: str, provider: str, conversation_id: str, offsets) -> list[dict]:
    """The completions of one conversation whose completing record starts at one of ``offsets`` of its archive payload."""
    wanted = sorted(set(offsets))
    if not wanted:
        return []
    return rows(conn.execute("SELECT * FROM native_replies WHERE agent_id=? AND provider=? AND conversation_id=? AND raw_offset IN ("
                             + ",".join("?" * len(wanted)) + ")", (agent_id, provider, conversation_id, *wanted)))


def agent_replies(conn, agent_id: str, *, after: int = 0, limit: int = PAGE_LIMIT) -> list[dict]:
    return rows(conn.execute("SELECT * FROM native_replies WHERE agent_id=? AND completion_sequence>? ORDER BY completion_sequence LIMIT ?",
                             (agent_id, after, limit)))


# ----- owner read boundary --------------------------------------------------------------------------------------------

def last_read(conn, agent_id: str, principal_id: str) -> int:
    row = conn.execute("SELECT last_read_sequence FROM native_reads WHERE agent_id=? AND principal_id=?", (agent_id, principal_id)).fetchone()
    return row[0] if row else 0


def mark_read(conn, agent_id: str, principal_id: str, sequence: int) -> int:
    """Move the owner's boundary forward to an existing completion. A sequence that is no completion of this agent is refused;
    a boundary behind the saved one changes nothing."""
    if sequence != 0 and reply_by_sequence(conn, agent_id, sequence) is None:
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
    """The newest completed reply of each operating supported global that is newer than the owner's boundary, with the
    agent's scope. Replies of every other registration stay in the archive for history readers but are never unread."""
    found = conn.execute(
        """SELECT r.*,a.profile_json,a.name AS agent_name,a.status AS profile_status,
        pr.kind AS principal_kind,pr.active AS principal_active FROM native_replies r
        JOIN agent_profiles a ON a.agent_id=r.agent_id LEFT JOIN principals pr ON pr.id=a.agent_id
        LEFT JOIN native_reads n ON n.agent_id=r.agent_id AND n.principal_id=?
        WHERE a.status='active' AND r.completion_sequence>COALESCE(n.last_read_sequence,0)
        AND r.completion_sequence=(SELECT MAX(l.completion_sequence) FROM native_replies l WHERE l.agent_id=r.agent_id)
        ORDER BY r.completed_at,r.id""", (principal_id,))
    return [{key: value for key, value in dict(row).items() if key not in ELIGIBILITY} for row in found if operating_global(row)]


def newest_sequence(conn, agent_id: str) -> int:
    return counters(conn, agent_id)["completion_sequence"]
