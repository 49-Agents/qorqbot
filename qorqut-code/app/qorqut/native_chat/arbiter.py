"""Every input to a session goes through ``InputArbiter``. The durable claim at the adapter's checkpoint is the crash boundary:
from it on an input is never sent again. Chat inputs wait for the session and outlive it; every other producer attempts once and
is told ``deferred``."""

from __future__ import annotations

import json
import logging
import re
import secrets
import threading
from typing import Callable, Mapping

from qorqut_operations.contracts import DomainError

from qorqut.bootstrap import compaction_opening
from qorqut.managed_runtime import mode

from . import store
from .commands import unrunnable
from .contracts import (INPUT_TYPES, InputRequest, InputResult, MAX_TEXT_CHARS, MESSAGE_MARKER_PREFIX, NativeChatError, ORIGIN_SYSTEM,
                        OwnerInputOutcome, RESULT_DEFERRED, RESULT_REJECTED, STATE_FAILED, STATE_SUBMITTED, STATE_SUBMITTING,
                        STATE_UNCERTAIN, STATE_UNDELIVERED, STATE_WAITING, TYPE_CHAT, TYPE_DIRECT, TYPE_NUDGE, TYPE_RECOVERY,
                        TYPE_TELEGRAM)
from .probe import (ProbeResult, REASON_CAPTURE_DISABLED, REASON_LIVE, REASON_NO_MARKER, REASON_PROCESS_GONE, REASON_SESSION_END,
                    REASON_UNSUPPORTED, REASON_UNSUPPORTED_RUNTIME, SessionProbe)
from .projection import marker_text
from .sessions import SessionRegistry
from .store import writes

LOG = logging.getLogger(__name__)
NOT_TYPED = "not_typed"
MANAGED_COMMAND = "managed_command"
SESSION_CLOSED = "session_closed"
TERMINAL_OFFLINE = "terminal_offline"
SESSION_STARTING = "session_starting"
MAX_BODY_CHARS = 70_000
ASLEEP = frozenset({REASON_NO_MARKER, REASON_PROCESS_GONE, REASON_SESSION_END})
# No later retry changes these.
_DEFINITIVE = {REASON_CAPTURE_DISABLED: "capture_disabled", REASON_UNSUPPORTED: "unsupported_target",
               REASON_UNSUPPORTED_RUNTIME: "unsupported_runtime"}
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def system_marker(request: InputRequest) -> str | None:
    if request.origin != ORIGIN_SYSTEM:
        return None
    message_turn = request.metadata.get("message_turn") is True
    return (MESSAGE_MARKER_PREFIX if message_turn else "") + secrets.token_hex(16)


class AgentLocks:
    """One re-entrant lock per agent, shared by whatever drives its session."""

    def __init__(self):
        self._guard, self._locks = threading.Lock(), {}

    def __call__(self, agent_id: str) -> threading.RLock:
        with self._guard:
            return self._locks.setdefault(agent_id, threading.RLock())

    def forget(self, agent_id: str) -> None:
        with self._guard:
            self._locks.pop(agent_id, None)


class PassLoop:
    """``run_once`` on a thread of its own, every ``interval`` seconds and when woken."""

    thread_name = title = ""

    def __init__(self, interval: float):
        self.interval, self._thread = interval, None
        self._stop_event, self._wake = threading.Event(), threading.Event()

    def start(self) -> None:
        if self._thread is None or not self._thread.is_alive():
            self._stop_event.clear()
            self._thread = threading.Thread(target=self._watch, name=self.thread_name, daemon=True)
            self._thread.start()

    def stop(self, timeout: float = 5) -> None:
        """A thread that survives is kept, so that a later stop can still prove the drain."""
        self._stop_event.set()
        self._wake.set()
        running = self._thread
        if running is not None:
            running.join(timeout)
            if running.is_alive():
                raise TimeoutError(f"{self.title} is still draining")
            self._thread = None

    def wake(self) -> None:
        self._wake.set()

    def _watch(self) -> None:
        while not self._stop_event.is_set():
            try:
                self.run_once()
            except Exception:
                logging.getLogger(type(self).__module__).debug("%s paused", self.title, exc_info=True)
            self._wake.wait(self.interval)
            self._wake.clear()


class StaleSession(Exception):
    """The session the input was admitted for is no longer the verified live one."""


def _answer(request, state, reason, session=None) -> InputResult:
    return InputResult(state, binding=store.binding_of(session) if session else None, origin=request.origin,
                       input_type=request.input_type, reason=reason)


class InputArbiter:
    """``adapters``: by transport, or the managed one alone. The chat that owns the arbiter sets ``wake`` and ``opener``."""

    def __init__(self, runtime, probe: SessionProbe, registry: SessionRegistry, adapters, *, locks: AgentLocks | None = None):
        self.adapters = dict(adapters) if isinstance(adapters, Mapping) else {"managed": adapters}
        self.runtime, self.probe, self.registry = runtime, probe, registry
        self.adapter, self.locks = self.adapters.get("managed"), locks or AgentLocks()
        self.wake: Callable[[], None] = lambda: None
        self.opener = None

    @property
    def database(self):
        return self.runtime.database

    def _in_terminals(self) -> bool:
        return mode.is_terminal(getattr(self.runtime, "paths", None))

    # ----- admission

    @staticmethod
    def validate(request: InputRequest) -> None:
        text, key, body, problem = request.text, request.source_key, request.body, None
        if request.input_type not in INPUT_TYPES:
            problem = "Unknown native input type"
        elif type(text) is not str or not text.strip() or len(text) > MAX_TEXT_CHARS:
            problem = f"Native input needs 1-{MAX_TEXT_CHARS} characters"
        elif _CONTROL.search(text):
            problem = "Native input cannot contain terminal control characters"
        elif not isinstance(key, str) or not 1 <= len(key) <= 200:
            problem = "A source key of 1-200 characters is required"
        elif body is not None and (type(body) is not str or len(body) > MAX_BODY_CHARS):
            problem = "The input display text is too long"
        elif request.sensitive and request.wait:
            problem = "A private payload is attempted once and never held while it waits"
        elif request.origin == ORIGIN_SYSTEM and request.principal_id is not None:
            problem = "A system input has no owner principal"
        elif request.input_type == TYPE_RECOVERY and not request.expected_binding:
            problem = "A recovery notice names the exact session it is for"
        if problem:
            raise NativeChatError("validation_error", problem)

    def submit(self, request: InputRequest, *, on_checkpoint: Callable[[], None] | None = None,
               on_admit: Callable[[object, dict], None] | None = None) -> InputResult:
        """An unavailable session is a result, not an error. ``on_checkpoint`` is the producer's own gate just before the claim: when
        it raises, nothing is typed. ``on_admit(uow, row)`` runs in the transaction that keeps a waiting input."""
        self.validate(request)
        found = self._submit(request, on_checkpoint, on_admit, may_wake=True)
        if isinstance(found, InputResult):
            return found
        # The open runs without the agent's lock, which the observer needs to adopt the new conversation.
        return self._open_for(found, request) or self._submit(request, on_checkpoint, on_admit, may_wake=False)

    def _open_for(self, profile: dict, request: InputRequest) -> InputResult | None:
        """None once the session is open. The owner's own Telegram input turns an off agent on and never waits for the open."""
        opener, agent_id, by_owner = self.opener, request.agent_id, request.input_type == TYPE_TELEGRAM
        try:
            if by_owner:
                opener.turn_on(agent_id)
            if not opener.wakeable(agent_id, owner=by_owner):
                return _answer(request, RESULT_DEFERRED, SESSION_CLOSED)
            opened = opener.wake(profile, request.input_type, wait=request.input_type == TYPE_DIRECT)
        except DomainError as error:
            return _answer(request, RESULT_DEFERRED, error.code)
        return _answer(request, RESULT_DEFERRED, SESSION_STARTING) if opened == "waking" else None

    def _submit(self, request, on_checkpoint, on_admit, *, may_wake):
        """The result, or the profile of an asleep agent that has to be opened first."""
        agent_id, profile = request.agent_id, self._profile(request.agent_id)
        if profile is None:
            return _answer(request, RESULT_REJECTED, "agent_unavailable")
        if self.opener is not None and not self.opener.offered(agent_id):
            return _answer(request, RESULT_REJECTED if request.wait else RESULT_DEFERRED, SESSION_CLOSED)
        with self.locks(agent_id):
            digest, attempt = store.request_hash(request), 1
            with self.database.read() as uow:
                prior = store.input_by_key(uow.connection, agent_id, request.source_key)
            if prior is not None:
                if prior["request_hash"] != digest:
                    raise NativeChatError("idempotency_conflict", "This source key was already used for a different input")
                if request.wait or prior["state"] != STATE_FAILED or not (prior["reason"] or "").startswith(NOT_TYPED):
                    return self._result(prior, created=False)
                attempt += prior["attempt"]
            observed = self.probe.observe(profile)
            reconciled = self.registry.reconcile(profile, observed)
            session = reconciled.session if reconciled.live else None
            if session is None:
                terminal = self._in_terminals()
                if (may_wake and not terminal and self.opener is not None and observed.reason in ASLEEP
                        and request.input_type in (TYPE_TELEGRAM, TYPE_DIRECT)):
                    return profile
                return self._unavailable(request, observed, terminal=terminal)
            refused = self._refusal(request, session, observed.observation)
            if refused:
                return _answer(request, RESULT_REJECTED, refused, session)
            admission = (request, digest, attempt, system_marker(request))
            if request.wait:
                return self._keep(session, *admission, on_admit)
            if (self._opening_pending(profile, session) or request.origin == ORIGIN_SYSTEM and self._notices_held(request.agent_id)
                    or request.origin != ORIGIN_SYSTEM and request.steer and self._being_replaced(request.agent_id)):
                return _answer(request, RESULT_DEFERRED, SESSION_STARTING, session)
            return self._attempt(profile, session, *admission, on_checkpoint)

    @staticmethod
    def _refusal(request, session, seen) -> str | None:
        if request.expected_binding and request.expected_binding != session["id"]:
            return "stale_session"
        if (request.input_type == TYPE_CHAT and session["transport"] == "managed"
                and unrunnable(session["provider"], request.text) is not None):
            return MANAGED_COMMAND
        if request.wait and not session["transcript_path"]:
            # Chat shows the archived conversation, and this session has none (yet).
            return "capture_not_ready" if seen is not None and seen.capture_enabled else "capture_disabled"
        return None

    def _profile(self, agent_id: str):
        with self.database.read() as uow:
            return store.active_profile(uow.connection, agent_id, self.runtime.paths)

    @staticmethod
    def _unavailable(request: InputRequest, observed: ProbeResult, *, terminal: bool = False) -> InputResult:
        final = _DEFINITIVE.get(observed.reason)
        return _answer(request, RESULT_REJECTED if final or request.wait else RESULT_DEFERRED,
                       final or (TERMINAL_OFFLINE if terminal else SESSION_CLOSED))

    def _result(self, row: dict, *, created: bool = True) -> InputResult:
        with self.database.read() as uow:
            session = store.get_session(uow.connection, row["session_id"])
        return InputResult(row["state"], row["id"], store.binding_of(session) if session else None, row["origin"], row["input_type"],
                           row["reason"], json.loads(row["evidence_json"]), created, row["marker"])

    def _insert(self, uow, session, request, digest, attempt, marker, state, reason=None, on_admit=None) -> dict:
        row = store.insert_input(uow.connection, session, request, digest, state=state, marker=marker, reason=reason, attempt=attempt)
        if on_admit is not None:
            on_admit(uow, row)
        retention = getattr(self.runtime, "overseer_retention", None)
        if retention is not None:
            retention.capture_owner_input(uow, session, request, row)
        return row

    def _keep(self, session, request, digest, attempt, marker, on_admit) -> InputResult:
        with writes(self.runtime, "native_chat.admit") as uow:
            row = self._insert(uow, session, request, digest, attempt, marker, STATE_WAITING, on_admit=on_admit)
            if request.input_type == TYPE_CHAT:
                self._owner_was_active(uow, request, row)
        self.wake()
        return self._result(row)

    def _owner_was_active(self, uow, request, row) -> None:
        from qorqut.agents.attention import enrolled_board
        from qorqut.management.identity import installation_owner
        if enrolled_board(uow, request.agent_id) and request.principal_id == installation_owner(uow):
            from qorqut.agents.attention_delivery import record_attention_activity
            record_attention_activity(uow, request.agent_id, "owner_message", row["created_at"], "native-input:" + row["id"],
                                      attention=self.runtime.application.ordubashy_attention)

    # ----- delivery

    @staticmethod
    def _opening_pending(profile, session) -> bool:
        """A session that waits for its handoff takes nothing before it."""
        return session["transport"] == "managed" and compaction_opening.waiting(profile["workspace"], session["conversation_id"])

    def _notices_held(self, agent_id: str) -> bool:
        """Whether a system input waits for the agent's next conversation. Its sender asks again and reaches that one."""
        compaction = getattr(self.runtime, "compaction", None)
        return compaction is not None and compaction.holds_notices(agent_id)

    def _being_replaced(self, agent_id: str) -> bool:
        """Whether an owner input that could enter the running turn waits for the next conversation instead, as Chat holds
        it back: this one is closing. Its sender asks again."""
        compaction = getattr(self.runtime, "compaction", None)
        return compaction is not None and compaction.under_way(agent_id)

    @staticmethod
    def _typed(origin: str, marker: str | None, input_type: str, text: str) -> str:
        return marker_text(marker, input_type, text) if marker and origin == ORIGIN_SYSTEM else text

    def _deliver(self, profile, session, text, steer, input_type, claim, gate=None):
        """``(outcome, adapter name, row)``; the row is what ``claim(uow)`` returned, None when nothing was claimed."""
        claimed = {}

        def checkpoint():
            if gate is not None:
                gate()
            seen = self.probe.observe(profile)
            if seen.reason != REASON_LIVE or not store.same_session(session, seen.observation):
                raise StaleSession()
            with writes(self.runtime, "native_chat.claim") as uow:
                row = claim(uow)
            claimed["row"] = row
        outcome, adapter = self._run(profile, session, text, steer, input_type, checkpoint, claimed)
        return outcome, adapter, claimed.get("row")

    def _attempt(self, profile, session, request, digest, attempt, marker, on_checkpoint) -> InputResult:
        """The row is created at the claim, so a deferral before it leaves nothing behind."""
        def claim(uow):
            return self._insert(uow, session, request, digest, attempt, marker, STATE_SUBMITTING, "claimed")
        text = self._typed(request.origin, marker, request.input_type, request.text)
        outcome, adapter, row = self._deliver(profile, session, text, request.steer, request.input_type, claim, on_checkpoint)
        if row is None:
            return _answer(request, RESULT_DEFERRED, outcome.reason or "not_delivered", session)
        row = self._settle(row, outcome, adapter, requeue=False)
        if outcome.status != "deferred":
            return self._result(row)
        return InputResult(RESULT_DEFERRED, row["id"], store.binding_of(session), row["origin"], row["input_type"], outcome.reason,
                           marker=row["marker"])

    def _run(self, profile, session, text, steer, input_type, checkpoint, claimed):
        served = "terminal" if self._in_terminals() else "managed"
        adapter = self.adapters.get(served)
        if adapter is None or session["transport"] != served:
            return OwnerInputOutcome("deferred", "unsupported_transport"), getattr(adapter, "name", "none")
        composer = {"replace_composer": True} if input_type == TYPE_CHAT else {}
        try:
            outcome = adapter.submit(profile, session, text, steer=steer,
                                     echo=input_type not in (TYPE_CHAT, TYPE_TELEGRAM, TYPE_NUDGE), checkpoint=checkpoint, **composer)
        except StaleSession:
            outcome = OwnerInputOutcome("deferred", "stale_session")
        except (DomainError, OSError, ValueError, KeyError, RuntimeError) as error:
            LOG.debug("Native input adapter raised for %s", session["agent_id"], exc_info=True)
            outcome = OwnerInputOutcome("uncertain" if claimed else "deferred", type(error).__name__)
        return outcome, adapter.name

    def _settle(self, row: dict, outcome, adapter: str, *, requeue: bool) -> dict:
        state, reason = outcome.status, outcome.reason
        if state == "deferred":
            state, reason = (STATE_WAITING, f"deferred:{reason}") if requeue else (STATE_FAILED, f"{NOT_TYPED}:{reason}")
        elif state not in (STATE_SUBMITTED, STATE_FAILED):
            state = STATE_UNCERTAIN
        with self.database.transaction(operation="native_chat.receipt") as uow:
            store.settle_input(uow.connection, row["id"], state, reason, {"adapter": adapter, **dict(outcome.receipt or {})},
                               (STATE_SUBMITTING,))
            return store.get_input(uow.connection, row["id"])

    # ----- waiting inputs

    def _waiting(self, agent_id) -> list[dict]:
        with self.database.read() as uow:
            return store.waiting_inputs(uow.connection, agent_id)

    def dispatch(self, agent_id: str) -> bool:
        """Try the oldest waiting input once, and return whether it was tried: a deferred head keeps the later ones behind it. A
        Chat message goes into whatever session is open now; any other belongs to the session it was admitted for."""
        with self.locks(agent_id):
            queued = self._waiting(agent_id)
            if not queued:
                return False
            profile = self._profile(agent_id)
            if profile is None:
                self._undeliver(queued, "agent_inactive")
                return False
            observed = self.probe.observe(profile)
            reconciled = self.registry.reconcile(profile, observed)
            queued, session = self._waiting(agent_id), reconciled.session
            if session is None or not reconciled.live:
                if queued and self.opener is not None and observed.reason in ASLEEP and self.opener.wakeable(agent_id):
                    self.opener.wake_quietly(profile, TYPE_CHAT)
                return False
            kept = [row for row in queued if row["session_id"] == session["id"] or row["input_type"] == TYPE_CHAT]
            if len(kept) < len(queued):
                self._undeliver([row for row in queued if row not in kept], "conversation_changed")
            if not kept or self._opening_pending(profile, session):
                return False
            head = kept[0]

            def claim(uow):
                if not store.claim_input(uow.connection, head):
                    raise StaleSession()
                return head
            text = self._typed(head["origin"], head["marker"], head["input_type"], head["body"] or "")
            outcome, adapter, row = self._deliver(profile, session, text, bool(head["steer"]), head["input_type"], claim)
            if row is None:
                LOG.info("Native input for %s is waiting: %s", agent_id, outcome.reason)
            else:
                self._settle(row, outcome, adapter, requeue=True)
            return True

    def _undeliver(self, rows: list[dict], reason: str) -> None:
        with self.database.transaction(operation="native_chat.undelivered") as uow:
            for row in rows:
                store.settle_input(uow.connection, row["id"], STATE_UNDELIVERED, reason, {}, (STATE_WAITING,))

    # ----- system inputs; ``expected_binding`` pins the exact session

    def admit_nudge(self, agent_id: str, source_key: str, text: str, *, wait: bool = False, metadata: Mapping | None = None,
                    expected_binding: str | None = None, on_checkpoint=None) -> InputResult:
        request = InputRequest(agent_id, TYPE_NUDGE, source_key, text, wait=wait, expected_binding=expected_binding, steer=True,
                               metadata=dict(metadata or {}))
        return self.submit(request, on_checkpoint=on_checkpoint)

    def admit_recovery(self, agent_id: str, source_key: str, text: str, *, expected_binding: str,
                       metadata: Mapping | None = None) -> InputResult:
        return self.submit(InputRequest(agent_id, TYPE_RECOVERY, source_key, text, expected_binding=expected_binding, steer=True,
                                        metadata=dict(metadata or {})))
