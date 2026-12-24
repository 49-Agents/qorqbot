"""Explicit agentic change-feed connection to the existing Operations inbox.

The caller supplies an opened layer and an admitted Operations write UOW. No
store, thread, runtime adapter, native session or separate transaction owner is
made here. The receiver cursor and ordinary inbox appends commit or roll back together.
"""

import json
import logging
import re
import time

from qorqut_operations.contracts import DomainError, utc_now
from qorqut_operations.discussion.events import emit_event
from qorqut_operations.global_agents import global_agent_ids, global_profile

from .inbox_schema import CONSUMER

SOURCE = "agentic_changes"
EVENT_TYPE = "agentic_layer_changed"
LOG = logging.getLogger(__name__)
_INSTANCE = re.compile(r"inst_[0-9a-f]{32}")
_CHANGE = re.compile(r"chg_[0-9a-f]{32}")

# The pass asks for the authoring lock without waiting (``scan(lock_timeout=0)``), so every instant another authoring
# write holds it is one skipped pass, and a line per pass buries the log. The first skip of a run is reported as it is;
# repeats are counted and summarised every few minutes, and a run that never gets the lock past the stall bound is named
# once. Any other failure keeps its own line, unchanged.
SKIP_SUMMARY_SECONDS = 600.0
SKIP_STALL_SECONDS = 60.0


class SkipLog:
    """Counts consecutive skipped passes for one reason, so the log shows the run rather than every pass."""

    def __init__(self, clock=time.monotonic):
        self._clock = clock
        self._started = None        # when the current run of consecutive skips began; None between runs
        self._run = 0               # skips in the current run
        self._stalled = False       # whether this run has already been reported as a stall
        self._summary_at = None     # when the last summary line was written
        self._since = 0             # skips since that summary
        self._longest = (0, 0.0)    # (skips, seconds) of the longest run seen since that summary

    def skipped(self, code: str, error_type: str) -> None:
        """Record one skip; log only the first of its run, a periodic summary, and a stall."""
        now = self._clock()
        if self._summary_at is None:
            self._summary_at = now
        if self._started is None:
            self._started = now
            self._run, self._stalled = 0, False
            LOG.warning("Agentic inbox reconcile failed: %s (%s)", code, error_type)
        self._run += 1
        self._since += 1
        lasted = now - self._started
        self._longest = max(self._longest, (self._run, lasted))
        if not self._stalled and lasted > SKIP_STALL_SECONDS:
            self._stalled = True
            LOG.warning("Agentic inbox reconcile stalled: the authoring lock stayed busy for %.0f s (%d skipped passes)",
                        lasted, self._run)
        if now - self._summary_at >= SKIP_SUMMARY_SECONDS:
            count, seconds = self._longest
            LOG.warning("Agentic inbox reconcile skipped: %d passes in the last %.0f min; longest run %d passes over %.0f s",
                        self._since, (now - self._summary_at) / 60.0, count, seconds)
            self._summary_at, self._since, self._longest = now, 0, (0, 0.0)

    def passed(self) -> None:
        """A scan ran: the run of skips is over."""
        self._started, self._run, self._stalled = None, 0, False


def recipient(connection):
    """One currently addressable saved Learning Applier UUID; never a display name."""
    holders = [identity for identity in global_agent_ids(connection)
               if global_profile(connection, identity)["profile"]["role"]["id"] == "learning-applier"]
    if len(holders) > 1:
        raise DomainError("invalid_configuration", "More than one active learning-applier agent is registered")
    if not holders:
        return None
    profile = global_profile(connection, holders[0])["profile"]
    return holders[0] if profile["scope"].get("global_capabilities") else None


class AgenticInboxBridge:
    def __init__(self, layer, *, clock=time.monotonic):
        self.layer = layer
        self._last_callback_failure = None
        # The throttled skip counter of this bridge's pass (see ``SkipLog``); the clock is injectable for its tests.
        self.skips = SkipLog(clock)

    @property
    def last_callback_failure(self):
        """Bounded in-memory observation of the last failed attached callback.

        A successful callback clears it. Direct calls do not change this
        observation; the durable cursor, not this diagnostic, controls retries.
        """
        return dict(self._last_callback_failure) if self._last_callback_failure is not None else None

    def _cursor(self, uow):
        instance_id = self.layer.instance_id
        row = uow.connection.execute(
            "SELECT instance_id,last_sequence FROM agentic_inbox_cursor WHERE consumer=?", (CONSUMER,)).fetchone()
        if row is not None and row["instance_id"] != instance_id:
            raise DomainError("agentic_instance_mismatch", "Agentic inbox is bound to a different module store")
        return instance_id, row["last_sequence"] if row is not None else 0, row is not None

    def _changes_after(self, cursor, *, limit):
        batch = self.layer.changes.list(after=cursor, limit=limit)
        if cursor > batch["head"]:
            raise DomainError("agentic_feed_rewound",
                              "Agentic feed is behind the persisted inbox cursor; explicit reconciliation is required")
        return batch

    @staticmethod
    def _result(instance_id, cursor, recipient_id, pending, delivered=0, self_skipped=0):
        return {"instance_id": instance_id, "cursor": cursor, "recipient_id": recipient_id,
                "delivered": delivered, "self_skipped": self_skipped, "pending": pending,
                "state": "recipient_unavailable" if recipient_id is None else ("pending" if pending else "idle")}

    def status(self, uow):
        """Read status without binding, initializing or advancing either store."""
        instance_id, cursor, _ = self._cursor(uow)
        batch = self._changes_after(cursor, limit=1)
        return self._result(instance_id, cursor, recipient(uow.connection), bool(batch["changes"]))

    def reconcile(self, uow, *, limit=100):
        """Drain at most limit finalized changes inside the caller's admitted write transaction.

        Direct callers must let exceptions leave their transaction so its
        event/cursor effects roll back. The attached callback provides a
        savepoint rollback boundary. Module consumer cursors are never touched.
        """
        uow.require_write()
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise DomainError("validation_error", "Agentic inbox limit must be an integer from 1 to 1000")
        instance_id, cursor, bound = self._cursor(uow)
        # Check the persisted cursor against the feed before any host write,
        # including when the recipient is unavailable.
        batch = self._changes_after(cursor, limit=min(100, limit))
        recipient_id = recipient(uow.connection)
        if not bound:
            uow.connection.execute(
                "INSERT INTO agentic_inbox_cursor(consumer,instance_id,last_sequence,updated_at) VALUES(?,?,0,?)",
                (CONSUMER, instance_id, utc_now()))
        if recipient_id is None:
            pending = bool(batch["changes"])
            return self._result(instance_id, cursor, None, pending)

        delivered = self_skipped = 0
        pending = False
        while delivered + self_skipped < limit:
            for change in batch["changes"]:
                sequence = change["sequence"]
                if type(sequence) is not int or sequence <= cursor:
                    raise DomainError("agentic_feed_invalid", "Agentic changes must be in strict sequence order")
                actor_id = change["attribution"]["actor_id"]
                if actor_id == recipient_id:
                    self_skipped += 1
                else:
                    if not uow.connection.execute("SELECT 1 FROM principals WHERE id=?", (actor_id,)).fetchone():
                        actor_id = None
                    event_id = emit_event(uow, project_id=None, source_type=SOURCE,
                        source_id=change["change_id"], source_revision=sequence, actor_id=actor_id,
                        event_type=EVENT_TYPE,
                        summary=f"Agentic change {change['change_id']}: {len(change['files'])} changed file(s).",
                        required=[recipient_id], visibility={"instance_id": instance_id,
                            "change_id": change["change_id"], "sequence": sequence, "recipient_id": recipient_id})
                    if event_id is None:
                        raise DomainError("agentic_delivery_failed", "Agentic change could not be appended to the inbox")
                    delivered += 1
                cursor = sequence
                uow.connection.execute(
                    "UPDATE agentic_inbox_cursor SET last_sequence=?,updated_at=? WHERE consumer=?",
                    (cursor, utc_now(), CONSUMER))
            pending = batch["has_more"]
            if not pending or delivered + self_skipped >= limit:
                break
            # Module pages are bounded more tightly than the host drain budget.
            batch = self._changes_after(cursor, limit=min(100, limit - delivered - self_skipped))
        return self._result(instance_id, cursor, recipient_id, pending, delivered, self_skipped)

    def visible_reference(self, ctx, row, uow):
        """A bounded reference only for the addressed current recipient and bound store."""
        if (ctx.principal_kind != "agent" or ctx.delegation_assignment_id is not None
                or row["project_id"] is not None or row["event_type"] != EVENT_TYPE):
            return None
        try:
            metadata = json.loads(row["visibility_json"])
        except (ValueError, TypeError, RecursionError):
            return None
        if not isinstance(metadata, dict) or set(metadata) != {"instance_id", "change_id", "sequence", "recipient_id"}:
            return None
        instance_id, change_id, sequence = (metadata[key] for key in ("instance_id", "change_id", "sequence"))
        if (not isinstance(instance_id, str) or _INSTANCE.fullmatch(instance_id) is None
                or not isinstance(change_id, str) or _CHANGE.fullmatch(change_id) is None
                or type(sequence) is not int or sequence < 1
                or change_id != row["source_id"] or sequence != row["source_revision"]
                or metadata["recipient_id"] != ctx.principal_id):
            return None
        binding = uow.connection.execute(
            "SELECT instance_id,last_sequence FROM agentic_inbox_cursor WHERE consumer=?", (CONSUMER,)).fetchone()
        if (binding is None or binding["instance_id"] != instance_id or sequence > binding["last_sequence"]
                or instance_id != self.layer.instance_id or recipient(uow.connection) != ctx.principal_id):
            return None
        return {"instance_id": instance_id, "change_id": change_id, "sequence": sequence}


def _reported(bridge, error):
    """Record and log one failed step of the agentic reconcile as a bounded diagnostic.

    No exception text, paths, attribution or file contents enter it. Pending durable work remains retryable. A busy
    authoring lock is what an ordinary pass of a busy installation sees: it is counted and summarised instead of one
    line per pass, and anything else is reported exactly as it was.
    """
    code = getattr(error, "code", None)
    if not isinstance(code, str) or re.fullmatch(r"[A-Za-z0-9_]{1,80}", code) is None:
        code = "agentic_callback_failed"
    error_type = type(error).__name__[:80]
    bridge._last_callback_failure = {"code": code, "error_type": error_type, "observed_at": utc_now()}
    if code == "lock_timeout":
        bridge.skips.skipped(code, error_type)
        return
    LOG.warning("Agentic inbox reconcile failed: %s (%s)", code, error_type)


def attach_agentic_inbox(runtime, layer, inbox):
    """Bind an installed layer to HostInbox and compose the existing nudge hook once.

    ``inbox`` is the host InboxService (or its HostInbox adapter). Call explicitly
    after the actual InboxService and NudgeBackend exist.
    """
    host = getattr(inbox, "host", inbox)
    backend = getattr(runtime, "inbox_nudges", None)
    if backend is None:
        raise DomainError("invalid_configuration", "Agentic inbox requires the existing inbox nudge backend")
    existing = getattr(runtime, "agentic_inbox_bridge", None)
    bound = getattr(host, "agentic_inbox_bridge", None)
    if existing is not None or bound is not None:
        if (isinstance(existing, AgenticInboxBridge) and existing is bound and existing.layer is layer
                and getattr(existing, "_backend", None) is backend
                and backend.before_reconcile is getattr(existing, "_scan", None)
                and backend.reconcile is getattr(existing, "_hook", None)):
            return existing
        raise DomainError("invalid_configuration", "Conflicting agentic inbox attachment")
    bridge = AgenticInboxBridge(layer)
    previous = backend.reconcile
    from qorqut.native_chat.nudges import pass_timing
    scanned = [True]   # whether this pass's scan ran, for the diagnostic the drain keeps while it lasts

    def scan():
        """Reconcile the module's external edits before the host write unit is opened.

        The scan walks and hashes the whole authoring tree and commits in the module store: it takes the authoring
        lock and its own transaction, so it runs with no host write unit open and holds no host writer. It never
        waits for the authoring lock, and a pass that cannot have it fails here alone: the host duties of the pass
        still run and the next pass scans again.
        """
        try:
            layer.changes.scan(lock_timeout=0)
        except Exception as error:
            scanned[0] = False
            _reported(bridge, error)
        else:
            scanned[0] = True
            bridge.skips.passed()

    def reconcile(uow):
        if previous is not None:
            previous(uow)
        connection = uow.connection
        connection.execute("SAVEPOINT agentic_inbox_drain")
        started = time.monotonic()
        try:
            # A restored/foreign feed must fail before draining can append events
            # that happen to fill the missing sequence numbers.
            bridge.status(uow)
            result = bridge.reconcile(uow)
        except Exception as error:
            connection.execute("ROLLBACK TO SAVEPOINT agentic_inbox_drain")
            connection.execute("RELEASE SAVEPOINT agentic_inbox_drain")
            _reported(bridge, error)
            return None
        else:
            connection.execute("RELEASE SAVEPOINT agentic_inbox_drain")
            # A scan that failed in this pass is the last failure there is to report, as when it ran here.
            if scanned[0]:
                bridge._last_callback_failure = None
            return result
        finally:
            pass_timing().part("agentic drain", time.monotonic() - started)

    bridge._backend, bridge._hook, bridge._scan = backend, reconcile, scan
    host.agentic_inbox_bridge = runtime.agentic_inbox_bridge = bridge
    backend.reconcile = reconcile
    backend.before_reconcile = scan
    return bridge
