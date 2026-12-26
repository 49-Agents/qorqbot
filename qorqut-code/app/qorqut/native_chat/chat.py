from __future__ import annotations

from contextlib import contextmanager
from dataclasses import replace
import json
import logging
from pathlib import Path
import time
import uuid

from qorqut_operations.contracts import DomainError, Principal
from qorqut import account_state
from qorqut.agents.global_scope import active_role_holder
from qorqut.agents.roles import WATCHER_ROLE
from qorqut.bootstrap import compaction_opening
from qorqut.composition.compactions import BLOCKED_TEXT, block_of
from qorqut.managed_runtime import mode, options
from qorqut.management import identity
from qorqut.management.identity import installation_owner, require_protected_control
from qorqut.native_archive import CaptureError

from . import selection, store, uploads
from .account_switch import AccountSwitch
from .adapters import ManagedAdapter, TerminalAdapter
from .arbiter import ASLEEP, AgentLocks, InputArbiter, MANAGED_COMMAND, SESSION_CLOSED, TERMINAL_OFFLINE
from .attachment import AttachmentService
from .captures import Indexer
from .commands import session_command, unrunnable
from .contracts import (InputRequest, NativeChatError, PROVIDER_RUNTIMES, PROVIDERS, RESULT_DEFERRED, RESULT_REJECTED,
                        RUNTIME_PROVIDERS, STATE_WAITING, TYPE_CHAT)
from .opener import SESSION_OPENING, SessionOpener, WAKE_TEXT
from .probe import (BINDING, ProbeResult, REASON_CAPTURE_DISABLED, REASON_CAPTURE_NOT_READY, REASON_LIVE, REASON_UNSUPPORTED,
                    REASON_UNSUPPORTED_RUNTIME, SessionProbe, _read_json)
from .projection import Lineage, SPEAKER_AGENT
from .reader import ConversationReader, entry_view, visible
from .service import NativeBackend
from .session_commands import SessionCommands
from .session_work import SessionWork
from .sessions import SessionRegistry
from .transcripts import ArchiveTranscripts
from .usage_limits import UsageLimits

LOG = logging.getLogger(__name__)
MAX_PAGE = 100
REASON_BINDING_NOT_READY = "binding_not_ready"
_UNREAD = object()

# One budget for a message that opens a session: another caller's open, the host's start and the binding.
OPEN_TOTAL_SECONDS = 45.0
OPEN_POLL_SECONDS = 0.25
OPEN_RECORD_SECONDS = 600.0  # how long the retry of an open that gave up is recognised by its key

CAPTURE_OFF = "Transcript capture is off for this agent, so Chat has no conversation to show"
NEEDS_HOST = "Chat needs this agent's native session on the host"
SUPPORTED = "Chat supports Claude Code and Codex agents only"
NOT_OPEN = "This agent's session is not open. Send the message again to start it"
NEEDS_PIN = "The binding_id of the session being written to is required"
NO_AGENT = ("not_found", "Select an active registered agent")
STARTING = (REASON_BINDING_NOT_READY, "The session is still starting; try again in a moment")


def _own(**messages) -> dict:
    """Refusals whose code is the reason itself."""
    return {code: (code, message) for code, message in messages.items()}


_REFUSALS = {
    **_own(capture_disabled=CAPTURE_OFF, unsupported_runtime=SUPPORTED, session_closed=NOT_OPEN,
           capture_not_ready="Transcript capture is on but this session has not published its transcript yet; send again shortly",
           managed_command="This command isn't available when Qorqbot runs the agent",
           session_command="Use /compact or /clear from the composer; it isn’t sent to the agent."),
    "unsupported_target": ("operation_unavailable", NEEDS_HOST),
    "stale_session": ("terminal_changed", "The agent's conversation changed; send again"),
    "agent_unavailable": NO_AGENT,
}
_TERMINAL_REFUSALS = {
    TERMINAL_OFFLINE: (TERMINAL_OFFLINE, "Start or resume the agent in its terminal first"),
    "stale_session": ("terminal_changed", "The terminal conversation changed; send again"),
}
# By the code of the manager's error, whose own message may carry paths.
_OPEN_REFUSALS = {
    **_own(cli_unavailable="The agent's client is not installed. Download it under Settings > Agents first",
           cli_not_signed_in="The agent's client is not signed in. Sign in under Settings > Agents first",
           resume_failed="The earlier conversation could not be resumed, so no session was started",
           resume_unavailable="The earlier conversation can't be continued because its file is missing. "
                              "Start a new conversation to carry on without it.",
           open_timeout="The session did not become ready in time; send again",
           open_busy="Several sessions are starting right now. Try again in a moment",
           host_unverified="A session of this agent could not be verified; try again shortly"),
    "session_opening": SESSION_OPENING,
    "session_closed": (SESSION_CLOSED, NOT_OPEN),
    "session_starting": STARTING,
}
# These the manager words for the owner.
_OWN_MESSAGE = frozenset({"cli_unavailable", "cli_not_signed_in", "resume_unavailable"})
# What the dashboard reads under ``session.managed``.
MANAGED_FIELDS = ("open", "phase", "activity", "usage", "turn_started_at", "can_stop", "pending", "last_turn_status", "turn_error",
                  "turn_error_kind", "account_problem", "closed_reason", "closed_text", "off")


def _invalid(message) -> DomainError:
    return DomainError("validation_error", message)


def _is_token(value) -> bool:
    return isinstance(value, str) and 8 <= len(value) <= 120


def _flag(read, agent_id, name) -> bool:
    """A flag that cannot be read never fails the view."""
    try:
        return read()
    except Exception:
        LOG.debug("The %s state of %s is unavailable", name, agent_id, exc_info=True)
        return False


# These take the chat as an argument because ``select`` is also called with a stand-in for it.
@contextmanager
def _exclusive(chat, agent_id):
    with chat.runtime.application.writer_admission.writer(), chat.arbiter.locks(agent_id):
        yield


@contextmanager
def _writes(chat, operation):
    with chat.database.transaction(operation="native_chat." + operation) as uow:
        chat.runtime.application.ensure_writes_open(uow)
        yield uow


def _running(probe, profile, provider, conversation):
    """The live observation of exactly this conversation, else None."""
    observed = probe.observe(profile)
    live = observed.observation if observed.reason == REASON_LIVE else None
    return live if live is not None and (live.provider, live.conversation_id) == (provider, conversation) else None


def _control(call, *args):
    try:
        return call(*args)
    except DomainError as error:
        refusal = _OPEN_REFUSALS.get(error.code, ("operation_unavailable", "The session could not be reached"))
        raise DomainError(*refusal, retryable=bool(error.retryable)) from None


def _confirmed(reply, name) -> bool:
    reply = reply if isinstance(reply, dict) else {}
    if reply.get("status") == "rejected":
        raise DomainError(*_REFUSALS[SESSION_CLOSED])
    return bool(reply.get(name))


def _find(captures, provider, conversation):
    return next((row for row in captures if (row["provider"], row["conversation_id"]) == (provider, conversation)), None)


def _default(conn, agent_id, captures, chosen):
    """The selected conversation or none. Only without a selection the newest binding's, else the last updated one."""
    if chosen is not None:
        return _find(captures, chosen.provider, chosen.conversation_id)
    latest = store.latest_session(conn, agent_id)
    return (latest and _find(captures, latest["provider"], latest["conversation_id"])
            or max(captures, key=lambda row: row["updated_at"], default=None))


def _asked(captures, default, conversation, provider):
    """The named conversation, never another in its place. Two providers may use the same id."""
    if conversation is None and provider is None:
        return default
    if conversation is None or provider is None:
        raise _invalid("conversation and provider are given together or not at all")
    if provider not in PROVIDERS:
        raise _invalid("provider must be claude or codex")
    found = _find(captures, provider, conversation)
    if found is None:
        raise DomainError("not_found", "That conversation was not captured for this agent")
    return found


def _waiting_compaction(runtime, uow, agent_id) -> dict | None:
    """The compaction that Chat shows as under way; an attempt that only left a block behind is none."""
    handoff, controller = getattr(runtime, "compaction_handoff", None), getattr(runtime, "compaction", None)
    waiting = None if handoff is None else handoff.rows(uow, agent_id)[0]
    if waiting is None or waiting["reason"] not in ("context", "owner"):
        return None
    left = block_of(uow.connection, agent_id) is not None and not (controller and controller.replacing(agent_id))
    return None if left else waiting


def _filed(waiting) -> bool:
    return bool(waiting.get("filed_at")) and waiting["filed_at"] >= waiting["requested_at"]


def _staged(profile, compaction_id):
    try:
        return compaction_opening.staged(profile["workspace"], compaction_id)
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _input_answer(conn, input_id, created) -> dict:
    """With the binding of the input's own session, which may have been replaced since."""
    row = store.get_input(conn, input_id)
    binding = store.public_bindings(conn, [row["session_id"]]).get(row["session_id"])
    return {"input": store.input_view(row, binding), "binding": binding, "created": created}


def _held_answer(conn, row, created) -> dict:
    if row["state"] == "released":
        return _input_answer(conn, row["input_id"], created)
    return {"input": store.held_input_view(row), "binding": None, "created": created, "held": True}


def _is_permission(decision) -> bool:
    return decision in ("allow", "deny")


def _check_decision(decision) -> None:
    answers = decision.get("answers") if isinstance(decision, dict) and set(decision) == {"answers"} else None
    if not _is_permission(decision) and not (isinstance(answers, dict) and 0 < len(answers) <= 20 and all(
            isinstance(question, str) and 0 < len(question) <= 2000 and isinstance(answer, str) and len(answer) <= 4000
            for question, answer in answers.items())):
        raise _invalid("The decision is allow, deny, or answers to the question's text")


def _check_answers(waiting, decision) -> None:
    """``waiting`` is the pending request. A question needs an answer under the exact text of everything it asks."""
    if waiting.get("kind") != "question":
        if not _is_permission(decision):
            raise _invalid("A permission request is answered with allow or deny")
        return
    if _is_permission(decision):
        raise _invalid("A question is answered with an answer to each of its questions")
    asked = {item.get("question") for item in waiting.get("questions") or [] if isinstance(item, dict)}
    if not asked or set(decision["answers"]) != asked:
        raise _invalid("Answer each question the session asked")
    if not all(map(str.strip, decision["answers"].values())):
        raise _invalid("Every question needs an answer")


class NativeChat:
    """The owner's Chat. Each call authorizes the owner again. Reading starts nothing; when Qorqut runs the agents, a message or a
    file for an agent without an open session opens one."""

    def __init__(self, runtime, *, probe: SessionProbe, registry: SessionRegistry, indexer: Indexer, arbiter: InputArbiter,
                 backend: NativeBackend, reader: ConversationReader | None = None, managed=None):
        self.runtime, self.probe, self.registry, self.indexer = runtime, probe, registry, indexer
        self.arbiter, self.backend, self.reader, self.managed = arbiter, backend, reader or ConversationReader(), managed
        self.transcripts = ArchiveTranscripts(runtime, indexer)
        self.locks = getattr(arbiter, "locks", None) or AgentLocks()
        self.attachment = AttachmentService(runtime, probe, self.locks)
        self.session_work = backend.session_work = SessionWork()
        # Late, because ``managed``, ``backend.wake``, ``adopt_session`` and the limits may be replaced.
        self.opener = arbiter.opener = SessionOpener(
            runtime, managed_of=lambda: self.managed, probe=probe, registry=registry, locks=self.locks,
            wake=lambda: self.backend.wake(), adopt=lambda profile: self.adopt_session(profile), failure=self._open_failure,
            limits=lambda: (OPEN_TOTAL_SECONDS, OPEN_POLL_SECONDS, OPEN_RECORD_SECONDS), work=self.session_work)
        backend.adopt, backend.release_held = self.adopt_session, self.release_held
        self.account_switch = AccountSwitch(self)
        self.usage_limits = backend.usage_limits = UsageLimits(self)
        self.session_commands = SessionCommands(self)

    @classmethod
    def build(cls, runtime, *, probe: SessionProbe | None = None, adapter=None, archive_factory=None, interval: float = 1.0,
              managed=None) -> "NativeChat":
        """Composed for both ways of running agents. ``adapter`` replaces the managed one."""
        def terminal_backend():  # attached to the runtime later
            return getattr(runtime, "terminal_backend", None)
        locks, registry = AgentLocks(), SessionRegistry(runtime)
        probe = probe or SessionProbe(managed=managed, terminal_backend=terminal_backend,
                                      terminal_mode=lambda: mode.is_terminal(runtime.paths))
        indexer = Indexer(runtime, archive_factory=archive_factory)
        adapters = {"managed": adapter or ManagedAdapter(managed), "terminal": TerminalAdapter(terminal_backend)}
        arbiter = InputArbiter(runtime, probe, registry, adapters, locks=locks)
        backend = NativeBackend(runtime, probe, registry, indexer, arbiter, locks, interval=interval, managed=managed)
        return cls(runtime, probe=probe, registry=registry, indexer=indexer, arbiter=arbiter, backend=backend, managed=managed)

    @property
    def database(self):
        return self.runtime.database

    def _terminals(self) -> bool:
        """Asked every time: the owner can switch while the service runs."""
        return mode.is_terminal(getattr(self.runtime, "paths", None))

    def _opens_sessions(self) -> bool:
        return not self._terminals() and self.managed is not None

    # ----- lifetime

    def start(self) -> None:
        if self.managed is not None:
            self.managed.start()
            from qorqut import agent_cli_sign_in
            agent_cli_sign_in.set_completion_handler(self._after_sign_in)
        self.backend.start()
        self.session_work.release("stop")  # a backup stops Chat and starts it again

    def _after_sign_in(self, provider, entry) -> None:
        def restart():
            try:
                self.account_switch.after_sign_in(provider, entry)
            except Exception:
                LOG.warning("The sessions were not restarted after the sign-in", exc_info=True)
                account_state.update_switch(provider, state="done")
        self.session_work.later("account-restart", restart)

    def stop_observer(self, timeout: float = 5) -> None:
        """``TimeoutError`` when something still runs after ``timeout`` seconds in all; it can be asked again."""
        deadline = time.monotonic() + timeout
        self.session_work.hold("stop")
        self.backend.stop_observer(timeout)
        try:
            self.session_work.wait(max(0.0, deadline - time.monotonic()))
        finally:
            runs = [getattr(getattr(self.runtime, name, None), "runs", None) for name in ("experience", "watcher")]
            drivers = [getattr(run, "driver", None) for run in (*runs, getattr(self.runtime, "workflow_runs", None))]
            for driver in {id(driver): driver for driver in drivers if driver is not None}.values():
                driver.settle()

    # ----- authorization

    def _target(self, uow, principal_id: str, agent_id: str) -> dict:
        """The agent's saved profile. An ended session's agent is inactive, and its conversation stays readable."""
        principal = uow.repository("principals").get(principal_id)
        if not principal or principal["kind"] != "human" or not principal["active"] or installation_owner(uow) != principal_id:
            raise DomainError("forbidden", "Agent chat is for the installation owner")
        from qorqut.sessions.view import is_session
        profile = store.active_profile(uow.connection, agent_id, self.runtime.paths, any_status=is_session(uow.connection, agent_id))
        if profile is None:
            raise DomainError(*NO_AGENT)
        return profile

    def _writable(self, uow, principal_id, agent_id) -> dict:
        profile = self._target(uow, principal_id, agent_id)
        self.runtime.application.ensure_writes_open(uow)
        return profile

    # ----- the session as the composer needs it

    def session_view(self, profile: dict, persisted: dict | None, observed: ProbeResult | None = None, chosen=_UNREAD) -> dict:
        """``persisted`` is the agent's open binding row: ``binding`` is given only while the observation matches exactly that row,
        and nothing is sent to another conversation than the ``chosen`` one."""
        terminal = self._terminals()
        observed = observed or self.probe.observe(profile)
        if chosen is _UNREAD:
            with self.database.read() as uow:
                chosen = selection.selected(uow.connection, profile["agent_id"])
        seen, found = observed.observation, observed.reason == REASON_LIVE
        relation = selection.relation(chosen, seen) if found else None
        live = found and relation not in (selection.CANDIDATE, selection.PENDING)
        captured = bool(live and seen.capture)
        bound = live and persisted is not None and store.same_session(persisted, seen)
        working, can_send = captured and bool(seen.working), captured and bound
        summary = None if terminal else self._managed_summary(profile)
        state = "live" if live else "offline"
        if live:
            connected = "Terminal connected" if terminal else "Session open"
            if can_send:
                reason, detail = REASON_LIVE, "Working…" if working else connected
            elif captured:
                reason, detail = REASON_BINDING_NOT_READY, connected + "; connecting to this session"
            elif seen.capture_enabled:
                reason, detail = REASON_CAPTURE_NOT_READY, connected + "; waiting for the session's transcript to be published"
            else:
                reason, detail = REASON_CAPTURE_DISABLED, CAPTURE_OFF
        elif found:
            reason = (selection.REASON_PENDING if relation == selection.PENDING else
                      selection.REASON_NO_SELECTION if chosen is None else selection.REASON_CANDIDATE)
            detail = f"Connecting to the conversation{' in Terminal' if terminal else ''}…"
        elif summary and observed.reason in ASLEEP:
            if summary["open"]:
                state, reason, detail = "live", REASON_BINDING_NOT_READY, "Starting the session…"
            else:
                reason, detail, can_send = SESSION_CLOSED, "Sending a message starts a session", True
        else:
            reason = observed.reason
            if terminal and reason != REASON_UNSUPPORTED and self._codex_in_terminal(profile):
                reason = REASON_UNSUPPORTED_RUNTIME
            detail = {REASON_UNSUPPORTED: NEEDS_HOST,
                      REASON_UNSUPPORTED_RUNTIME: "Only Claude Code agents can run in terminals" if terminal else SUPPORTED}.get(
                reason, "Start or resume the agent in its terminal" if terminal else "Start the session by sending a message")

        def conversation(shown):
            return {name: getattr(seen, name) if shown else None for name in ("provider", "conversation_id", "transport")}
        return {"state": state, "reason": reason, "can_send": can_send, "working": working, **conversation(live),
                "binding": store.binding_of(persisted).public() if bound else None, "detail": detail,
                "selection": None if chosen is None else chosen.public(terminal=terminal),
                "candidate": conversation(True) if relation == selection.CANDIDATE else None,
                **({"launch_commands": ["claude"], "execution": mode.TERMINAL} if terminal else {"managed": summary})}

    def _codex_in_terminal(self, profile: dict) -> bool:
        """The owner's stored choice decides. Without one only a Codex profile needs the costly check of which client is ready."""
        try:
            stored = options.read(getattr(self.runtime, "paths", None), profile["agent_id"]).client
        except Exception:
            return False
        return stored == "codex" if stored is not None else (
            options.profile_client(profile) == "codex" and self._client_of(profile) == "codex")

    def _managed_summary(self, profile: dict) -> dict:
        """``off``: the owner ended the session, and only the owner's own input starts it again. A closed one that is not off is
        asleep."""
        agent_id, found = profile["agent_id"], None
        try:
            found = self.managed.snapshot(agent_id) if self.managed is not None else None
        except Exception:
            LOG.debug("Managed session state is unavailable for %s", agent_id, exc_info=True)
        found = found if isinstance(found, dict) else {}
        limit, ended = account_state.held(agent_id), found
        if limit is not None:  # its messages wait for this, also while it is closed
            ended = {**found, "turn_error_kind": "usage_limit", "provider": limit["provider"],
                     "turn_error_resets_at": limit["resets_at"], "turn_error_resets_text": limit["resets_text"]}
        summary = {**{name: found.get(name) for name in MANAGED_FIELDS}, "open": bool(found.get("open")),
                   "can_stop": bool(found.get("can_stop")),
                   "pending": [dict(item) for item in found.get("pending") or () if isinstance(item, dict)],
                   "account_problem": self._account_problem(ended), "off": self._is_off(agent_id)}
        if self._is_blocked(agent_id):
            summary.update(last_turn_status="error", turn_error=BLOCKED_TEXT, turn_error_kind=None, account_problem=None,
                           closed_text=BLOCKED_TEXT)
        return summary

    def _is_blocked(self, agent_id: str) -> bool:
        return _flag(lambda: self.opener.blocked(agent_id), agent_id, "blocked")

    def _is_off(self, agent_id: str) -> bool:
        return _flag(lambda: self.opener.is_off(agent_id), agent_id, "on/off")

    @staticmethod
    def _account_problem(found: dict):
        """The notice for a last turn that ended in a usage limit or a sign-in problem."""
        kind, provider = found.get("turn_error_kind"), found.get("provider")
        if kind not in ("usage_limit", "sign_in") or provider not in PROVIDERS:
            return None
        try:
            return account_state.problem(provider, kind, found.get("turn_error_resets_at"), found.get("turn_error_resets_text"))
        except Exception:
            LOG.debug("The account notice could not be composed", exc_info=True)
            return None

    # ----- reads

    def state(self, principal_id: str, agent_id: str, *, before: int | None = None, limit: int = 50, conversation: str | None = None,
              provider: str | None = None) -> dict:
        """The default conversation, or the captured one that ``conversation`` and ``provider`` name together."""
        with self.database.read() as uow:
            profile, conn = self._target(uow, principal_id, agent_id), uow.connection
            counters, captures = store.counters(conn, agent_id), store.agent_captures(conn, agent_id)
            persisted, chosen = store.live_session(conn, agent_id), selection.selected(conn, agent_id)
            default = _default(conn, agent_id, captures, chosen)
            capture = _asked(captures, default, conversation, provider)
            inputs, held = store.recent_inputs(conn, agent_id, 30), store.held_inputs(conn, agent_id, 30)
            # A waiting message goes to the session that is open now, also when it was written for an earlier one.
            goes_to = {row["id"]: persisted["id"] if persisted and row["state"] == STATE_WAITING else row["session_id"]
                       for row in inputs}
            bindings = store.public_bindings(conn, list(goes_to.values()))
            last_read = store.last_read(conn, agent_id, principal_id)
            continues = self._continues(uow, captures, capture)
            compaction = self._compaction_view(uow, agent_id)
        session = {**self.session_view(profile, persisted, chosen=chosen), "compaction": compaction}
        entries, older, info, rendered = self._page(principal_id, profile, capture, before, limit, continues)
        return {"agent_id": agent_id, "name": store.profile_label(profile), "session": session, "revision": counters["revision"],
                "cursor": counters["revision"], "conversation": info,
                "conversations": [{**{name: row[name] for name in ("conversation_id", "provider", "updated_at")},
                                   "current": row is default} for row in captures],
                "entries": entries, "older": older, "rendered_boundary": rendered,
                "inputs": [store.input_view(row, bindings.get(goes_to[row["id"]])) for row in inputs],
                "held": [store.held_input_view(row) for row in held],
                "last_read_sequence": last_read, "newest_sequence": counters["completion_sequence"]}

    def history(self, principal_id: str, agent_id: str, *, before: int, limit: int = 50, conversation: str | None = None,
                provider: str | None = None) -> dict:
        with self.database.read() as uow:
            profile, conn = self._target(uow, principal_id, agent_id), uow.connection
            captures = store.agent_captures(conn, agent_id)
            default = _default(conn, agent_id, captures, selection.selected(conn, agent_id))
            capture = _asked(captures, default, conversation, provider)
        entries, older, _, rendered = self._page(principal_id, profile, capture, before, limit)
        return {"entries": entries, "older": older, "rendered_boundary": rendered}

    def _continues(self, uow, captures, capture) -> dict | None:
        """The captured conversation that a compaction closed to open this one; Chat loads it above."""
        handoff = getattr(self.runtime, "compaction_handoff", None)
        if handoff is None or capture is None:
            return None
        link, provider = handoff.continued(uow, capture["agent_id"], capture["conversation_id"]), capture["provider"]
        if link is None or _find(captures, provider, link["conversation_id"]) is None:
            return None
        return {"conversation_id": link["conversation_id"], "provider": provider, "at": link["at"], "reason": link["reason"]}

    def _page(self, principal_id, profile, capture, before, limit, *continues):
        limit = max(1, min(int(limit), MAX_PAGE))
        return ([], None, None, 0) if capture is None else self._entries(principal_id, profile, capture, before, limit, *continues)

    def _entries(self, principal_id, profile, capture, before, limit, continues=None):
        """The entries, the ``before`` of the older page, the conversation's info, and the newest completion sequence that this page
        shows: a client marks no more than that as read."""
        agent_id, provider, conversation = profile["agent_id"], capture["provider"], capture["conversation_id"]
        info = {"conversation_id": conversation, "provider": provider, "complete": bool(capture["complete"]),
                "finalized": bool(capture["finalized"]), "error": capture["error_code"],
                "captured_length": capture["captured_length"], "continues": continues}
        if not capture["receipt_id"]:
            return [], None, info, 0
        archive = self.indexer.archive(profile)
        try:
            receipt, state = archive.load_receipt(capture["receipt_id"]), json.loads(capture["index_state_json"])
            window = self.reader.window(archive, receipt, provider, conversation, before=before, limit=limit,
                                        indexed_offset=capture["indexed_offset"], hidden_from=state.get("hidden_from"),
                                        hidden_until=state.get("hidden_until"))
        except (CaptureError, ValueError) as error:
            info["error"] = getattr(error, "code", "archive_unavailable")
            return [], None, info, 0
        with self.database.read() as uow:
            conn, found = uow.connection, window.entries
            markers = store.conversation_markers(conn, agent_id, provider, conversation, [entry.marker for entry in found],
                                                 (capture["transcript_path"], receipt.source_path))
            replies = {row["raw_offset"]: row for row in store.replies_at(conn, agent_id, provider, conversation,
                                                                          [entry.offset for entry in found])}
            sends = store.sent_messages(conn, agent_id, [identity for entry in found for identity in entry.receipts])
            shown = visible(found, replies, sends)
            named = [reference for entry, _ in shown for reference in entry.references or ()]
            cards = getattr(self.runtime, "user_input", None) if named else None
            references = {} if cards is None else cards.owner_references(principal_id, named, uow)
        lineage = Lineage(agent_id, provider, conversation, receipt.archive_id)
        return ([entry_view(entry, lineage, markers, row, sends, references) for entry, row in shown], window.older, info,
                max((row["completion_sequence"] for entry, row in shown if row is not None and entry.speaker == SPEAKER_AGENT),
                    default=0))

    def check_events(self, principal_id: str, agent_id: str) -> None:
        with self.database.read() as uow:
            self._target(uow, principal_id, agent_id)

    def events(self, principal_id: str, agent_id: str, cursor: int, *, limit: int = 200):
        """At most one event, which says to read the state again, and the agent's revision. The cursor may be ahead of that after a
        database was restored."""
        with self.database.read() as uow:
            profile = self._target(uow, principal_id, agent_id)
            counters = store.counters(uow.connection, agent_id)
            latest = counters["revision"]
            if cursor >= latest:
                return [], latest
            waiting = store.waiting_input_count(uow.connection, agent_id)
        data = {"revision": latest, "newest_sequence": counters["completion_sequence"], "waiting": waiting}
        if not self._terminals():
            data["managed"] = self._managed_summary(profile)
        return [{"cursor": latest, "kind": "changed", "data": data}], latest

    def mark_read(self, principal_id: str, agent_id: str, sequence: int) -> dict:
        if type(sequence) is not int or sequence < 0:
            raise _invalid("A reply sequence is required")
        with self.database.transaction(operation="native_chat.read") as uow:
            self._writable(uow, principal_id, agent_id)
            current = store.mark_read(uow.connection, agent_id, principal_id, sequence)
            newest = store.newest_sequence(uow.connection, agent_id)
        return {"last_read_sequence": current, "newest_sequence": newest}

    # ----- input held while a compaction replaces the conversation

    def _compaction_view(self, uow, agent_id: str) -> dict | None:
        waiting = _waiting_compaction(self.runtime, uow, agent_id)
        return None if waiting is None else self._compaction_view_for_row(waiting)

    def _compaction_view_for_row(self, waiting: dict) -> dict:
        flow = getattr(getattr(self.runtime, "compaction", None), "_flows", {}).get(waiting["agent_id"])
        gave_up = flow and flow.get("row") == waiting["id"] and (
            flow.get("stopping") is not None or flow.get("stage") == "replacing")
        return {"id": waiting["id"], "reason": waiting["reason"], "stage": "replacing" if _filed(waiting) or gave_up else "asking",
                "requested_at": waiting["requested_at"]}

    def _holding(self, uow, profile: dict) -> dict | None:
        """The compaction to hold input for: only one that can move on without that input."""
        agent_id, controller = profile["agent_id"], getattr(self.runtime, "compaction", None)
        waiting = _waiting_compaction(self.runtime, uow, agent_id)
        moves = waiting is not None and (
            store.live_session(uow.connection, agent_id) is not None or controller is not None and controller.replacing(agent_id)
            or _staged(profile, waiting["id"]) is not None or _filed(waiting))
        return waiting if moves else None

    def _hold(self, request: InputRequest) -> dict | None:
        """The answer for a message that is held, or None when it is sent the ordinary way."""
        agent_id, key = request.agent_id, request.source_key
        if not self._opens_sessions():
            return None

        def holding(uow):
            waiting = self._holding(uow, profile)
            return None if waiting is None or store.input_by_key(uow.connection, agent_id, key) is not None else waiting
        with _exclusive(self, agent_id):
            with self.database.read() as uow:
                profile = self._target(uow, request.principal_id, agent_id)
                prior = store.held_input_by_key(uow.connection, agent_id, key)
                if prior is not None:
                    if prior["request_hash"] != store.held_request_hash(request):
                        raise DomainError("idempotency_conflict", "This idempotency key was already used for another message")
                    return _held_answer(uow.connection, prior, False)
                if holding(uow) is None:
                    return None
            self._check_message(profile, request)
            with _writes(self, "hold") as uow:
                waiting = holding(uow)
                if waiting is None:
                    return None
                answer = _held_answer(uow.connection, store.insert_held_input(uow.connection, waiting["id"], request), True)
            marker = _staged(profile, waiting["id"])
            if marker and marker.get("paused") and not marker.get("received"):  # no prompt received the opening
                compaction_opening.rearm(profile["workspace"])
                self.backend.wake()
            return answer

    def release_held(self, profile: dict) -> None:
        """Admit the held messages to the fresh conversation of their compaction, and to no other."""
        agent_id = profile["agent_id"]
        if not self._opens_sessions():
            return
        with self.arbiter.locks(agent_id):
            with self.database.read() as uow:
                conn = uow.connection
                waiting = store.rows(conn.execute(
                    "SELECT * FROM native_held_inputs WHERE agent_id=? AND state='held' ORDER BY sequence", (agent_id,)))
                live = store.live_session(conn, agent_id)
                compactions = {name: conn.execute("SELECT * FROM compactions WHERE id=?", (name,)).fetchone()
                               for name in {row["compaction_id"] for row in waiting}}
                ended = {row[0] for row in conn.execute(
                    "SELECT DISTINCT conversation_id FROM native_sessions WHERE agent_id=? AND ended_at IS NOT NULL", (agent_id,))}
            for held in waiting:
                compaction = compactions[held["compaction_id"]]
                if compaction is None or compaction["opened_at"] is None:
                    continue
                opened, asked = (json.loads(compaction[name] or "null") or {} for name in ("opened_json", "request_json"))
                fresh, current = opened.get("session"), live and live["conversation_id"]
                if not fresh:
                    self._settle_held("undeliver_held", held, "undelivered", reason="compaction_ended")
                elif current == fresh:
                    self._release(held, live)
                # The closed conversation is still bound until the registry adopts the fresh one.
                elif fresh in ended if live is None else current not in (opened.get("closed"), asked.get("session_id")):
                    self._settle_held("undeliver_held", held, "undelivered", reason="conversation_changed")

    def _release(self, held, session) -> None:
        with self.database.read() as uow:
            prior = store.input_by_key(uow.connection, held["agent_id"], held["source_key"])
        if prior is None:
            request = InputRequest(held["agent_id"], TYPE_CHAT, held["source_key"], held["body"] or "", body=held["body"],
                                   wait=True, principal_id=held["principal_id"], expected_binding=session["id"],
                                   sensitive=bool(held["sensitive"]), steer=True, metadata=json.loads(held["metadata_json"]))
            input_id = self.arbiter.submit(request, on_admit=lambda uow, row: store.settle_held_input(
                uow.connection, held["id"], "released", input_id=row["id"])).input_id
        else:
            input_id = prior["id"]
        if input_id:
            self._settle_held("release_held", held, "released", input_id=input_id)

    def _settle_held(self, operation, held, state, **outcome) -> None:
        with _writes(self, operation) as uow:
            store.settle_held_input(uow.connection, held["id"], state, **outcome)

    # ----- files

    def upload(self, principal_id, agent_id, key, expected_binding, name, data):
        """A file for an asleep agent opens its session, like a message, and belongs to the binding that comes up."""
        uploads.validate(key, name, data)
        with _exclusive(self, agent_id):
            with self.database.read() as uow:
                profile = self._writable(uow, principal_id, agent_id)
                waiting = self._holding(uow, profile) if self._opens_sessions() else None
            if waiting is not None:
                saved = uploads.save(self.runtime.root, profile, principal_id, f"compaction:{waiting['id']}", key, name, data)
                return {**saved, "binding_id": None, "held": True}
        if self._opens_sessions() and not self._managed_summary(profile)["open"] and self._asleep(profile):
            expected_binding = self.opener.open(profile, WAKE_TEXT, "upload:" + key, notice=True)
        with _exclusive(self, agent_id):
            with self.database.read() as uow:
                profile = self._writable(uow, principal_id, agent_id)
                persisted = store.live_session(uow.connection, agent_id)
            session = self.session_view(profile, persisted)
            terminal = session.get("execution") == mode.TERMINAL
            if not session["can_send"] or session["binding"] is None:
                if terminal:
                    raise DomainError(TERMINAL_OFFLINE, "Start the agent in Terminal before sending files")
                if (session.get("managed") or {}).get("open"):
                    raise DomainError(*STARTING)
                raise DomainError(SESSION_CLOSED, "Send a message to start the session, then attach files")
            if not expected_binding or session["binding"]["binding_id"] != expected_binding:
                raise DomainError("terminal_changed", "The agent conversation changed; send again")
            saved = uploads.save(self.runtime.root, profile, principal_id, expected_binding, key, name, data)
        return saved if terminal else {**saved, "binding_id": expected_binding}

    def thread_upload_target(self, principal_id):
        with self.database.read() as uow:
            return self._target(uow, principal_id, identity.private_participants(uow)[1])["agent_id"]

    def upload_thread(self, principal_id, agent_id, key, name, data):
        """For the coordinator that ``thread_upload_target`` named before the file was read; a running session is not needed."""
        uploads.validate(key, name, data)
        with _exclusive(self, agent_id):
            with self.database.read() as uow:
                profile = self._writable(uow, principal_id, agent_id)
                if identity.private_participants(uow)[1] != agent_id:
                    raise DomainError("revision_conflict", "The attachment recipient changed; try again")
            return uploads.save(self.runtime.root, profile, principal_id, "thread", key, name, data)

    # ----- messages

    def send(self, principal_id: str, agent_id: str, text: str, key: str, expected_binding: str | None = None,
             new_conversation: bool = False) -> dict:
        """Admit a message and return at once; the backend delivers it. ``expected_binding`` is the session the page showed, and is
        left out only when none is open. A repeat of ``key`` returns the first input, also after its session has ended.
        ``new_conversation`` gives up an earlier conversation that cannot be resumed."""
        if not self._terminals() and session_command(text) is not None:
            raise DomainError(*_REFUSALS["session_command"])
        if not _is_token(key):
            raise _invalid("An idempotency key of 8-120 characters is required")
        if not isinstance(new_conversation, bool):
            raise _invalid("new_conversation is true or false")
        if new_conversation and expected_binding is not None:
            raise _invalid("A new conversation can only be started when no session is open")
        with self.database.read() as uow:
            profile = self._target(uow, principal_id, agent_id)
        request = InputRequest(agent_id, TYPE_CHAT, store.chat_source_key(principal_id, key), text, wait=True,
                               principal_id=principal_id, steer=True)
        held = None if new_conversation else self._hold(request)
        if held is not None:
            return held
        terminal = self._terminals()
        if terminal and new_conversation:
            raise _invalid("A new conversation can only be started for an agent Qorqbot runs")
        if not _is_token(expected_binding) and (terminal or expected_binding is not None):
            raise _invalid(NEEDS_PIN)
        if not terminal:
            # A pin whose session has closed since opens the agent again, as a message without one does.
            if expected_binding is None or self._asleep(profile):
                expected_binding = self._binding_for_open(profile, request, key, new_conversation)
            else:
                self.opener.turn_on(agent_id)
        # The opening message is with the client already: kept with the input, so that no other process is given it.
        staged = getattr(self.managed, "staged_uuid", None)
        handed = staged is not None and staged(agent_id, text) is not None
        try:
            result = self.arbiter.submit(replace(request, expected_binding=expected_binding,
                                                 metadata={"opened_session": True} if handed else {}))
        except NativeChatError as error:
            raise DomainError("idempotency_conflict" if error.code == "idempotency_conflict" else "validation_error",
                              error.message) from None
        if result.state in (RESULT_REJECTED, RESULT_DEFERRED):
            refusals = {**_REFUSALS, **_TERMINAL_REFUSALS} if terminal else _REFUSALS
            raise DomainError(*refusals.get(result.reason, ("operation_unavailable", "Chat cannot send to this agent now")))
        account_state.ask(agent_id)
        with self.database.read() as uow:
            return _input_answer(uow.connection, result.input_id, result.created)

    def _check_message(self, profile, request) -> None:
        try:
            self.arbiter.validate(request)
        except NativeChatError as error:
            raise _invalid(error.message) from None
        if unrunnable(self._client_of(profile), request.text) is not None:
            raise DomainError(*_REFUSALS[MANAGED_COMMAND])

    def _binding_for_open(self, profile: dict, request: InputRequest, key: str, new_conversation: bool) -> str:
        """The session a message without a pin is for: the one of its first try, or one that is opened with it."""
        agent_id = profile["agent_id"]
        with self.arbiter.locks(agent_id):
            with self.database.read() as uow:
                prior = store.input_by_key(uow.connection, agent_id, request.source_key)
            if prior is not None:
                return prior["session_id"]
            self._check_message(profile, request)
            live = self.registry.reconcile(profile, self.probe.observe(profile))
            if live.live and live.session is not None:
                if self.opener.opened_by(agent_id, key):  # the retry of an open that gave up before its session was up
                    return live.session["id"]
                raise _invalid(NEEDS_PIN)
            if request.text.strip() == "/exit":
                raise DomainError(SESSION_CLOSED, "There is no open session to end")
        # Without the lock, which the observer needs to adopt the new conversation. A wake notice goes first while an earlier
        # message waits, and to find out whether a usage limit still stands.
        with self.database.read() as uow:
            waits = store.has_waiting_inputs(uow.connection, agent_id)
        waits = waits or account_state.held(agent_id) is not None
        return self.opener.open(profile, WAKE_TEXT if waits else request.text, key, new_conversation, notice=waits)

    def _client_of(self, profile: dict) -> str | None:
        """The client that an open would run now."""
        try:
            if self.managed is not None:
                return self.managed.client_for(profile)
        except Exception:
            LOG.debug("The client of %s could not be resolved", profile["agent_id"], exc_info=True)
        return RUNTIME_PROVIDERS.get(store.profile_runtime(profile))

    def _asleep(self, profile: dict) -> bool:
        with self.arbiter.locks(profile["agent_id"]):
            return not self.registry.reconcile(profile, self.probe.observe(profile)).live

    @staticmethod
    def _open_failure(error: DomainError) -> DomainError:
        """What the owner reads. The error behind it stays on it for the log."""
        code, message = _OPEN_REFUSALS.get(error.code, ("driver_unavailable", "The session could not be started"))
        own = str(getattr(error, "message", "") or "")
        mapped = DomainError(code, own if own and error.code in _OWN_MESSAGE else message, retryable=bool(error.retryable))
        mapped.original_code, mapped.original_message = error.code, own[:300]
        return mapped

    # ----- controls of a managed session

    def _managed_session(self, principal_id: str, agent_id: str, expected_binding, *, pinned: bool) -> tuple[dict, dict | None]:
        """The profile, and the session view when a pin was given. The caller holds the agent's lock."""
        if (pinned or expected_binding is not None) and not _is_token(expected_binding):
            raise _invalid(f"The binding_id of the session being controlled is {'required' if pinned else 'invalid'}")
        with self.database.read() as uow:
            profile = self._target(uow, principal_id, agent_id)
            require_protected_control(uow, principal_id, "human", [agent_id])
            persisted = store.live_session(uow.connection, agent_id)
        if self._terminals():
            raise DomainError("not_managed", "This agent runs in its terminal")
        if self.managed is None:
            raise DomainError("managed_unavailable", "Qorqbot cannot run this agent's session right now")
        if expected_binding is None:
            return profile, None
        session = self.session_view(profile, persisted)
        if session["binding"] is None or session["binding"]["binding_id"] != expected_binding:
            raise DomainError("terminal_changed", "The agent conversation changed; try again")
        return profile, session

    def interrupt(self, principal_id: str, agent_id: str, expected_binding) -> dict:
        with self.arbiter.locks(agent_id):
            self._managed_session(principal_id, agent_id, expected_binding, pinned=True)
            stopped = _confirmed(_control(self.managed.interrupt, agent_id), "sent")
        self.backend.wake()
        return {"stopped": stopped}

    def answer(self, principal_id: str, agent_id: str, expected_binding, request_id, decision) -> dict:
        """``decision``: ``"allow"``, ``"deny"`` or ``{"answers": {question: answer}}``."""
        if not isinstance(request_id, str) or not 1 <= len(request_id) <= 200:
            raise _invalid("request_id is required")
        _check_decision(decision)
        gone = DomainError("not_found", "This request is no longer waiting for an answer")
        with self.arbiter.locks(agent_id):
            self._managed_session(principal_id, agent_id, expected_binding, pinned=True)
            # Read from the session itself: the page may show a request that was answered since.
            pending = (_control(self.managed.status, agent_id) or {}).get("pending") or []
            waiting = next((item for item in pending if isinstance(item, dict) and item.get("request_id") == request_id), None)
            if waiting is None:
                raise gone
            _check_answers(waiting, decision)
            if not _confirmed(_control(self.managed.answer, agent_id, request_id, decision), "delivered"):
                raise gone
        self.backend.wake()
        return {"answered": True}

    def close(self, principal_id: str, agent_id: str, expected_binding=None) -> dict:
        """End the session and turn the agent off. The intent is stored first, and put back when the close fails."""
        with self.arbiter.locks(agent_id):
            self._managed_session(principal_id, agent_id, expected_binding, pinned=False)
            before = self.opener.desired(agent_id)
            self.opener.turn_off(agent_id)
            try:
                closing = bool(_control(self.managed.close, agent_id, "graceful"))
            except DomainError:
                if before is not None:
                    self.opener.set_desired(agent_id, before)
                raise
        self.backend.wake()
        return {"closing": closing}

    def turn_on(self, principal_id: str, agent_id: str) -> dict:
        """The owner's Turn on in the Watcher's read-only view, which takes no message: ``stopped`` becomes ``running``, any
        other state stays, and nothing is sent."""
        with self.arbiter.locks(agent_id):
            with self.database.read() as uow:
                self._writable(uow, principal_id, agent_id)
                if agent_id != active_role_holder(uow.connection, WATCHER_ROLE):
                    raise DomainError("forbidden", "Only the Watcher is turned on this way")
            turned = self.opener.is_off(agent_id)
            if turned:
                self.opener.turn_on(agent_id)
        self.backend.wake()
        return {"turned_on": turned}

    def attachment_state(self, principal_id: str, agent_id: str) -> dict:
        with self.database.read() as uow:
            self._target(uow, principal_id, agent_id)
            require_protected_control(uow, principal_id, "human", [agent_id])
        if not self._terminals():
            raise DomainError("not_found", "Chat endpoint is not registered")
        return self.attachment.state(agent_id)

    # ----- the selected conversation

    def adopt_session(self, profile: dict) -> None:
        """Select what the agent's session runs now; the observer's next pass retries what is refused."""
        observed, agent_id = self.probe.observe(profile), profile["agent_id"]
        if observed.reason != REASON_LIVE:
            return
        with self.database.read() as uow:
            current, owner = selection.selected(uow.connection, agent_id), installation_owner(uow)
        live = observed.observation
        if owner is None or current is not None and current.holds(live):
            return
        try:
            self.select(owner, agent_id, live.provider, live.conversation_id, 0 if current is None else current.generation)
        except DomainError:
            LOG.debug("Conversation adoption deferred for %s", agent_id, exc_info=True)

    def select(self, principal_id: str, agent_id: str, provider, conversation, expected_generation) -> dict:
        """Show the conversation that the agent's client verifiably runs now; the caller's id is no proof.
        ``expected_generation`` is the selection's generation that the caller saw, 0 without one."""
        if provider not in PROVIDERS:
            raise _invalid("provider must be claude or codex")
        try:
            conversation = str(uuid.UUID(conversation))
        except (ValueError, TypeError, AttributeError):
            raise _invalid("conversation_id must be a native conversation id") from None
        if type(expected_generation) is not int or expected_generation < 0:
            raise _invalid("expected_generation is required")
        terminal, runtime = mode.is_terminal(getattr(self.runtime, "paths", None)), PROVIDER_RUNTIMES[provider]
        place, shown = ("terminal", "terminal") if terminal else ("session", "session's")
        with _exclusive(self, agent_id):
            with self.database.read() as uow:
                profile = self._target(uow, principal_id, agent_id)
                require_protected_control(uow, principal_id, "human", [agent_id])
                self.runtime.application.ensure_writes_open(uow)
                current = selection.selected(uow.connection, agent_id)
            if (0 if current is None else current.generation) != expected_generation:
                raise DomainError("revision_conflict", "The selected conversation changed; reload and try again")
            live = _running(self.probe, profile, provider, conversation)
            if live is None:
                raise DomainError("not_found", f"The {shown} conversation is still connecting")
            from qorqut.bootstrap.native_binding import NativeBindingAdapter
            adapter = getattr(self.runtime, "native_binding_adapter", None) or NativeBindingAdapter(self.runtime)
            if current is not None and current.holds(live):
                self._publish_local_binding(adapter, profile, current)
                return {"selection": current.public(terminal=terminal), "changed": False}
            registration = self._candidate_marker(profile, agent_id, conversation, runtime, place)["registration_id"]
            try:
                binding, old_state = adapter.verify(agent_id, registration, conversation,
                                                    previous=None if current is None else current.binding)
            except DomainError:
                binding = {}
            if (binding.get("session_id"), binding.get("runtime")) != (conversation, runtime):
                raise DomainError("not_found", f"That conversation is not verifiably running in this agent's {place}")
            latest = _running(self.probe, profile, provider, conversation)
            # The binding names the client process; the owner of a managed observation is its host.
            if (latest is None or (latest.pid, latest.started) != (binding.get("pid"), binding.get("started"))
                    or getattr(latest, "transport", None) != "managed"
                    and (latest.owner or f"{latest.pid}:{latest.started}") != binding.get("owner")):
                raise DomainError("revision_conflict", f"The {shown} conversation changed; reconnecting")
            with self.runtime.resolver.require_agentic_view().read_snapshot():
                context = self.runtime.agent_context(Principal(agent_id, "agent"))
            self.runtime.inbox.start_session(context, registration, conversation, binding.get("event") or "startup", binding=binding,
                                             old_state=old_state, expected_generation=expected_generation, owner_selection=True)
            with _writes(self, "select") as uow:
                store.bump(uow.connection, agent_id)
                chosen = selection.selected(uow.connection, agent_id)
            self._publish_local_binding(adapter, profile, chosen)
        self.backend.wake()
        return {"selection": chosen.public(terminal=terminal), "changed": True}

    @staticmethod
    def _publish_local_binding(adapter, profile, chosen):
        """The selection is stored by now, and the agent's supervisor retries a publication that fails."""
        publish = getattr(adapter, "publish_local", None)
        if publish is not None:
            try:
                publish(profile, chosen)
            except (OSError, ValueError, KeyError, DomainError):
                LOG.warning("Local native binding publication deferred", exc_info=True)

    @staticmethod
    def _candidate_marker(profile: dict, agent_id: str, conversation: str, runtime: str, place: str = "session") -> dict:
        """The hook's claim about the conversation; ``select`` verifies it."""
        claims = {"session_id": conversation, "agent_id": agent_id, "runtime": runtime, "workspace": profile["workspace"]}
        try:
            marker = _read_json(Path(profile["workspace"]) / BINDING) or {}
        except (OSError, ValueError, TypeError):
            marker = {}
        if any(marker.get(name) != value for name, value in claims.items()) or not isinstance(marker.get("registration_id"), str):
            raise DomainError("not_found", f"That conversation is not the one running in this agent's {place}")
        return marker
