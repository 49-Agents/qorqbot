"""Types each owner message of a Telegram chat into its agent's session. Like the owner's Chat it steers: an agent in the middle
of a turn gets it between two steps, and while its conversation is being replaced the input waits for the new one. The input
names the inbox event of the same words, so the inbox notices do not tell that conversation twice
(``qorqut.native_chat.direct_inputs``). A private payload's inbox copy is only a marker and is announced as ever."""
import json
import logging
import re
import sqlite3

from qorqut.agents.global_scope import active_global
from qorqut.managed_runtime import mode
from qorqut.native_chat.contracts import (InputRequest, NativeChatError, RESULT_DEFERRED, STATE_FAILED, STATE_SUBMITTED, STATE_UNCERTAIN,
                                          TYPE_TELEGRAM)
from qorqut_operations.contracts import DomainError
from qorqut_operations.inbox.event_ids import names as event_names
from . import store
from .config import AGENT_CHATS
from .inbound import LABELS
from .outbox import enqueue_notice

LOGGER = logging.getLogger(__name__)
INPUTS = "telegram_owner_inputs"
MAX_PER_CYCLE = 3
# By deferral reason. The first three are also codes of older records, and read as a session's now.
NOTICE_REASONS = {
    "terminal_absent": "its session is not running",
    "terminal_unverified": "its session is not running the expected client",
    "terminal_unsupported": "its session cannot be reached from here",
    "session_closed": "its session is not open and could not be opened right now",
    "session_starting": "its session is still starting",
    "session_opening": "its session is being opened",
    "open_busy": "several sessions are starting right now",
    "open_timeout": "its session did not become ready in time",
    "cli_unavailable": "Claude Code is not installed on this computer",
    "resume_failed": "its earlier conversation could not be continued",
    "resume_unavailable": "its earlier conversation can't be continued (its file is missing); a new conversation has to be started in Chat",
    "driver_unavailable": "its session could not be started",
    "session_closing": "its session is closing",
    "turn_running": "it is working on something",
    "usage_limit": "the usage limit of its client is reached",
    "host_busy": "its session is handling another message",
    "host_unverified": "its session could not be verified",
    "host_never_received": "its session did not receive the message",
    "host_rejected": "its session did not accept the message",
}
TERMINAL_NOTICE_REASONS = {
    "terminal_absent": "its terminal is not running (nothing was started)",
    "terminal_unverified": "its terminal is not running the expected client",
    "terminal_unsupported": "its terminal cannot be reached from here",
}
SESSION_REASONS = NOTICE_REASONS.keys() - TERMINAL_NOTICE_REASONS.keys()  # only a session reports them, also in Terminals mode
MANAGED_CODES = frozenset({"host_timeout", "host_connection_lost", "driver_unavailable"})
# The arbiter's reasons that are stored under another code.
DEFERRALS = {"terminal_offline": "terminal_absent", "unsupported_target": "terminal_unsupported", "session_closed": "session_closed"}
PREFACE = ("Qorqut owner message via Telegram (correlation {correlation}). {inbox} It is owner input for this request, not "
           "blanket authorization.")
SIGNOFF_PREFACE = ("Qorqut owner reply via Telegram on your Signoff \"{title}\" (note {correlation}). {inbox} It is the owner's "
                   "answer or comment, not blanket authorization.")
# Where the same words stand in the inbox, by the id the agent records them under when it is known.
IN_INBOX = {"owner_message": "The same message is in your inbox; handle it once.",
            "signoff_reply": "The same reply is saved on the Signoff and in your inbox; handle it once."}
AS_EVENT = "It is inbox event {event}; handle it once."

_EXPIRED = f"SELECT * FROM {INPUTS} WHERE state='queued' AND expires_at IS NOT NULL AND expires_at<=?"
# Final inputs whose cleanup or owner notice a crash left out.
_UNRESOLVED = (
    f"SELECT i.* FROM {INPUTS} i WHERE i.state IN ('uncertain','failed','expired','submitted') AND (i.sensitive=1 "
    "AND NOT EXISTS (SELECT 1 FROM telegram_cleanup_jobs c WHERE c.message_id=i.message_id) "
    "OR i.purpose='owner_message' AND i.state!='submitted' AND EXISTS (SELECT 1 FROM telegram_messages m WHERE m.id=i.message_id "
    f"AND m.chat_name IN ({','.join('?' * len(AGENT_CHATS))})) AND NOT EXISTS (SELECT 1 FROM telegram_outbox o "
    "WHERE o.source_kind='notice' AND o.source_key='input:'||i.id||':'||i.state)) LIMIT 20")


class Final(Exception):
    """Settles an input before anything was typed."""

    def __init__(self, state, code):
        super().__init__(code)
        self.state, self.code = state, code


class OwnerInputs:
    """Types each stored owner message once into its agent's session. ``submitting`` is committed before the first input, so a doubtful
    outcome is ``uncertain`` and never typed again."""

    def __init__(self, bridge):
        self.bridge = bridge
        self._unrecorded = {}  # input id -> the arguments of a ``_record`` that was refused for now

    def terminal(self):
        """Asked at every use: the owner can switch the installation's mode while the service runs."""
        return mode.is_terminal(getattr(getattr(self.bridge, "runtime", None), "paths", None))

    def arbiter(self):
        return getattr(getattr(self.bridge.runtime, "native_chat", None), "arbiter", None)

    def run(self):
        worked = self.flush()
        worked = self.reconcile() or worked
        for _ in range(MAX_PER_CYCLE):
            if not self.deliver_next():
                break
            worked = True
        return worked

    def deliver_next(self):
        """Only the oldest queued input of each agent is a candidate."""
        now = self.bridge.now()
        with self.bridge.read() as uow:
            rows = store.query(
                uow, f"SELECT i.* FROM {INPUTS} i WHERE i.state='queued' AND (i.next_attempt_at IS NULL OR i.next_attempt_at<=?) "
                f"AND NOT EXISTS (SELECT 1 FROM {INPUTS} e WHERE e.agent_id=i.agent_id AND e.state='queued' "
                "AND (e.created_at, e.rowid)<(i.created_at, i.rowid)) ORDER BY i.created_at, i.rowid LIMIT 10", now)
        busy = {arguments[0]["agent_id"] for arguments in self._unrecorded.values()}
        row = next((row for row in rows if row["agent_id"] not in busy), None)
        if row is None:
            return False
        self.attempt(row, now)
        return True

    def attempt(self, row, now):
        if row["expires_at"] and row["expires_at"] <= now:
            return self._settle(row, "expired", "expired")
        entered = []
        try:
            verdict = self._submit(row, now, entered)
        except Final as exc:
            verdict = exc.state, exc.code
        except NativeChatError as exc:
            verdict = "failed", "invalid_input" if exc.code == "validation_error" else exc.code
        except DomainError as exc:
            if exc.code in store.MISMATCH_CODES and not entered:
                raise
            verdict = "uncertain" if entered else "deferred", exc.code
            if exc.code == "validation_error":
                verdict = "failed", "invalid_input"
        except Exception:
            LOGGER.exception("Owner input delivery failed unexpectedly")
            verdict = "uncertain" if entered else "deferred", "internal_error"
        if verdict[0] == "deferred":
            self._defer(row, verdict[1], now, allow_submitting=bool(entered))
        else:
            self._settle(row, *verdict)

    def _submit(self, row, now, entered):
        """``(state, code[, receipt])``; ``entered`` is filled when the intent to type is committed."""
        text, profile, event = self._load(row, now)
        arbiter = self.arbiter()
        if arbiter is None:
            return "deferred", self._unavailable()

        def checkpoint():
            # The arbiter can wait for long, so everything is judged again in the transaction that commits the intent.
            with self.bridge.write("input.checkpoint") as uow:
                inputs = uow.repository(INPUTS)
                current = inputs.get(row["id"])
                if current is None or current["state"] != "queued":
                    raise DomainError("revision_conflict", "The owner input changed before it was typed")
                if store.target_fingerprint(self._authorize(uow, row)) != store.target_fingerprint(profile):
                    raise DomainError("binding_changed", "The target registration changed while the input waited")
                self._check_unhandled(uow, row)
                inputs.update(row["id"], {"state": "submitting", "attempts": current["attempts"] + 1, "next_attempt_at": None},
                              expected_revision=current["revision"])
            entered.append(True)
        # The source key keeps a repeated request from being typed again; the arbiter never stores a sensitive text.
        metadata = {"purpose": row["purpose"]}
        if event is not None and not row["sensitive"]:
            metadata["inbox_event"] = event
        result = arbiter.submit(InputRequest(row["agent_id"], TYPE_TELEGRAM, "telegram:" + row["id"], text, sensitive=bool(row["sensitive"]),
                                             steer=True, metadata=metadata), on_checkpoint=checkpoint)
        state, reason, receipt = result.state, result.reason, dict(result.evidence) or None
        if state == STATE_SUBMITTED:
            return "submitted", None, receipt
        if state == STATE_UNCERTAIN:
            return "uncertain", reason, receipt
        if state == STATE_FAILED:
            return "failed", reason
        reason = DEFERRALS.get(reason, reason or self._unavailable())
        waits = (state == RESULT_DEFERRED or reason == "stale_session") and reason != "terminal_unsupported"
        return "deferred" if waits else "failed", reason

    def _unavailable(self):
        return "terminal_unavailable" if self.terminal() else "session_unavailable"

    def _authorize(self, uow, row):
        """The target's profile, while everything the input froze when it was accepted still holds. A mismatch of the pinned identity
        is raised as it is: the input waits for the operator."""
        bridge, agent_id = self.bridge, row["agent_id"]
        binding = bridge.check_binding(uow)
        if (row["owner_principal_id"], row["config_generation"], row["binding_fingerprint"]) != (
                binding["owner"], binding["generation"], binding["fingerprint"]):
            raise Final("failed", "binding_changed")
        agent = uow.repository("principals").get(agent_id)
        profile = store.first(uow, "SELECT * FROM agent_profiles WHERE agent_id=? AND status='active'", agent_id)
        if not agent or not agent["active"] or profile is None or active_global(uow.connection, agent_id) is None:
            raise Final("failed", "agent_unavailable")
        if row["purpose"] == "owner_message":
            message = store.message(uow, row["message_id"])
            chat = message and bridge.config.destination(message["chat_id"], message["message_thread_id"], message["chat_name"])
            if not chat or chat.agent_id != agent_id:
                raise Final("failed", "binding_changed")
            try:
                bridge.check_agent_chat(uow, chat)
            except DomainError:
                raise Final("failed", "binding_changed") from None
        if store.target_fingerprint(profile) != row["target_fingerprint"]:
            raise Final("failed", "target_changed")
        return profile

    @staticmethod
    def _event_id(row):
        """The inbox event of the row's message as a number, or None."""
        event = str(row.get("inbox_event_id"))
        if not re.fullmatch("0|[1-9][0-9]{0,18}", event) or int(event) >= 2 ** 63:
            return None
        return int(event)

    @classmethod
    def _check_unhandled(cls, uow, row):
        """A message that the agent acknowledged in its inbox is not typed as well. Any doubt counts as not acknowledged; a Signoff
        reply and a secret, whose inbox copy is redacted, are always typed."""
        event, owner, agent = cls._event_id(row), row["owner_principal_id"], row["agent_id"]
        if row["purpose"] != "owner_message" or row["sensitive"] or event is None:
            return
        try:
            handled = store.first(
                uow, "SELECT 1 FROM inbox_deliveries d JOIN inbox_events e ON e.id=d.event_id "
                "JOIN agent_messages m ON m.event_id=e.id AND m.id=e.source_id WHERE d.agent_id=? AND d.event_id=? "
                "AND d.acknowledged_at IS NOT NULL AND e.project_id IS NULL AND e.source_type='agent_messages' "
                "AND e.event_type='direct_message' AND e.actor_id=? AND m.id=? AND m.sender_id=? AND m.recipient_id=? "
                "AND m.current_sender_id=? AND m.current_recipient_id=? LIMIT 1",
                agent, event, owner, row["correlation_id"], owner, agent, owner, agent)
        except sqlite3.Error:
            LOGGER.warning("Inbox acknowledgement lookup failed; the owner input is delivered", exc_info=True)
            return
        if handled:
            raise Final("cancelled", "inbox_acknowledged")

    @classmethod
    def _inbox_event(cls, uow, row):
        """The inbox event that tells this agent the same words, or ``None``."""
        if row["purpose"] == "owner_message":
            return cls._event_id(row)
        found = store.first(
            uow, "SELECT e.id FROM inbox_deliveries d JOIN inbox_events e ON e.id=d.event_id WHERE d.agent_id=? "
            "AND e.source_type='signoffs' AND e.source_id=? AND json_array_length(e.visibility_json,'$.note_ids')=1 "
            "AND json_extract(e.visibility_json,'$.note_ids[0]')=?", row["agent_id"], row["signoff_id"], row["correlation_id"])
        return found["id"] if found else None

    def _load(self, row, now):
        """``(the exact text to type, the target's profile, the inbox event of the same words or None)``."""
        correlation = row["correlation_id"]
        with self.bridge.read() as uow:
            profile = self._authorize(uow, row)
            self._check_unhandled(uow, row)
            message = store.message(uow, row["message_id"])
            if row["purpose"] == "signoff_reply":
                saved = store.first(uow, "SELECT n.body, s.preview_json FROM signoff_notes n JOIN signoffs s ON s.id=n.signoff_id "
                                    "WHERE n.id=? AND s.id=?", correlation, row["signoff_id"])
            else:
                saved = store.first(uow, "SELECT body FROM agent_messages WHERE id=?", correlation)
            event = self._inbox_event(uow, row)
            inbox = IN_INBOX[row["purpose"]] if event is None else AS_EVENT.format(event=event_names(uow, [event])[event])
        if message is None or saved is None:
            raise Final("failed", "message_missing")
        if row["purpose"] == "owner_message":
            preface = PREFACE.format(correlation=correlation, inbox=inbox)
        else:
            title = " ".join(str(json.loads(saved["preview_json"]).get("title", "")).split())[:120].replace('"', "'")
            preface = SIGNOFF_PREFACE.format(title=title, correlation=correlation, inbox=inbox)
        text = f"{preface}\n\n{saved['body']}"
        if row["sensitive"]:
            secret = self.bridge.spool.take(row["spool_id"], now) if row["spool_id"] else None
            if secret is None:
                raise Final(*(("expired", "expired") if row["expires_at"] <= now else ("failed", "spool_lost")))
            text += "\n" + secret
        return text, profile, event

    def _notice(self, uow, row, message, state, text):
        """A chat that is no agent chat any more gets none, and nothing falls back to another chat."""
        if message["chat_name"] in AGENT_CHATS:
            enqueue_notice(self.bridge, uow, message["chat_name"], text, f"input:{row['id']}:{state}")

    def _defer(self, row, reason, now, *, allow_submitting=False):
        """The owner is told once for as long as the agent has a queue."""
        bridge = self.bridge
        delay = min(30.0, 2.0 * 2 ** min(row["attempts"], 5)) * (0.5 + bridge.rng.random() * 0.5)
        with bridge.write("input.defer") as uow:
            inputs = uow.repository(INPUTS)
            current = inputs.get(row["id"])
            if current is None or current["state"] != "queued" and not (allow_submitting and current["state"] == "submitting"):
                return
            changes = {"state": "queued", "deferral_reason": reason, "next_attempt_at": store.plus(now, delay)}
            if current["state"] == "queued":
                changes["attempts"] = current["attempts"] + 1
            if current["purpose"] == "owner_message" and current["notice_sent_at"] is None and not store.first(
                    uow, f"SELECT 1 FROM {INPUTS} WHERE agent_id=? AND state='queued' AND notice_sent_at IS NOT NULL", row["agent_id"]):
                message = store.message(uow, current["message_id"])
                self._notice(uow, row, message, "queued", self._queued_text(message, reason, current["sensitive"]))
                changes["notice_sent_at"] = now
            inputs.update(row["id"], changes, expected_revision=current["revision"])
        bridge.wake()

    def _queued_text(self, message, reason, sensitive):
        if not self.terminal() or reason in SESSION_REASONS:
            why = NOTICE_REASONS.get(reason, "its session is not ready for input")
            then, end = "delivered when its session can take it", "interrupted"
        else:
            why = TERMINAL_NOTICE_REASONS.get(reason, "its terminal is busy or not ready for input")
            then, end = "typed into the terminal when the composer is free", "started or interrupted"
        kept = "Only a redacted marker is in the agent's inbox; the text is kept briefly" if sensitive else "It is also in the agent's inbox"
        return (f"Your message is queued for the {LABELS.get(message['chat_name'], 'agent')} agent because {why}. {kept} and will be {then}. "
                f"Nothing was {end}.")

    def _settle(self, *arguments):
        """A result that cannot be recorded now is kept in memory and recorded later; the input is never typed again."""
        if not self._recorded(arguments):
            self._unrecorded[arguments[0]["id"]] = arguments

    def _recorded(self, arguments):
        try:
            self._record(*arguments)
        except DomainError as exc:
            if exc.code not in store.HELD:
                raise
            return False
        return True

    def flush(self):
        done = [key for key, arguments in list(self._unrecorded.items()) if self._recorded(arguments) and self._unrecorded.pop(key)]
        return bool(done)

    def _record(self, row, state, code, receipt=None):
        now = self.bridge.now()
        with self.bridge.write("input.settle") as uow:
            current = uow.repository(INPUTS).get(row["id"])
            if current is None or current["state"] in ("submitted", "expired", "cancelled"):
                return
            changes = {"submitted_at": now} if state == "submitted" else {}
            if receipt is not None:
                changes["receipt_json"] = receipt
            self._close(uow, row, current, now, state=state, error_code=code, **changes)
        if row["spool_id"]:
            self.bridge.spool.delete(row["spool_id"])
        self.bridge.wake()

    def _close(self, uow, row, current, now, **changes):
        changes |= {"deferral_reason": None, "next_attempt_at": None}
        uow.repository(INPUTS).update(row["id"], changes, expected_revision=current["revision"])
        self._after(uow, {**current, **changes}, now)

    def _after(self, uow, row, now):
        """The cleanup and the notice of a final state, in the transaction of that state."""
        message, state = store.message(uow, row["message_id"]), row["state"]
        if row["sensitive"]:
            store.cleanup_secret(uow, message, state, now=now)
        if row["purpose"] != "owner_message" or state not in ("uncertain", "failed", "expired"):
            return
        session, agent = not self.terminal() or self._managed(row), f"the {LABELS.get(message['chat_name'], 'agent')} agent"
        if state == "expired":
            text = (f"Your secret input for {agent} expired before it could be delivered and was discarded. "
                    "Ask the agent to request it again.")
        elif state == "failed":
            how = "delivered to its session" if session else "typed into its terminal"
            text = f"Your message to {agent} could not be {how} ({row['error_code']}). It is in the agent's inbox."
        else:
            where, again, check = ("its session", "sent", "its Chat") if session else ("the terminal", "typed", "the terminal")
            text = (f"Your message to {agent} may or may not have reached {where}, and it will not be {again} again. "
                    f"It is in the agent's inbox; check {check} before resending.")
        self._notice(uow, row, message, state, text)

    @staticmethod
    def _managed(row):
        """Whether an input that settles in Terminals mode had gone to a session."""
        receipt = row.get("receipt_json")
        if isinstance(receipt, str):
            try:
                receipt = json.loads(receipt)
            except ValueError:
                receipt = None
        return (isinstance(receipt, dict) and receipt.get("transport") == "managed"
                or row.get("error_code") in MANAGED_CODES | SESSION_REASONS)

    def reconcile(self):
        """Closes what expired in the queue and what a crash left open."""
        bridge, chats = self.bridge, tuple(AGENT_CHATS)
        now = bridge.now()
        if not bridge.has_work(lambda uow: store.first(uow, _EXPIRED, now) or store.first(uow, _UNRESOLVED, *chats)):
            return False
        with bridge.write("input.reconcile") as uow:
            expired = store.query(uow, _EXPIRED, now)
            for row in expired:
                self._close(uow, row, uow.repository(INPUTS).get(row["id"]), now, state="expired", error_code="expired")
            unresolved = store.query(uow, _UNRESOLVED, *chats)
            for row in unresolved:
                self._after(uow, row, now)
        for row in expired:
            if row["spool_id"]:
                bridge.spool.delete(row["spool_id"])
        return bool(expired or unresolved)
