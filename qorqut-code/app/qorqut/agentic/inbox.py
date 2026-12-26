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
SKIP_SUMMARY_SECONDS = 600.0
SKIP_STALL_SECONDS = 60.0
_INSTANCE = re.compile(r"inst_[0-9a-f]{32}")
_CHANGE = re.compile(r"chg_[0-9a-f]{32}")
_FAILED = "Agentic inbox reconcile failed: %s (%s)"


class SkipLog:
    """Logs the first of a run of skipped passes, a run that lasts too long, and a periodic summary."""

    def __init__(self, clock=time.monotonic):
        self._clock = clock
        self._summary_at, self._since, self._longest = None, 0, (0, 0.0)
        self.passed()

    def skipped(self, code: str, error_type: str) -> None:
        now = self._clock()
        if self._summary_at is None:
            self._summary_at = now
        if self._started is None:
            self._started = now
            LOG.warning(_FAILED, code, error_type)
        self._run += 1
        self._since += 1
        lasted = now - self._started
        self._longest = max(self._longest, (self._run, lasted))
        if lasted > SKIP_STALL_SECONDS and not self._stalled:
            self._stalled = True
            LOG.warning("Agentic inbox reconcile stalled: the authoring lock stayed busy for %.0f s (%d skipped passes)",
                        lasted, self._run)
        if now - self._summary_at >= SKIP_SUMMARY_SECONDS:
            LOG.warning("Agentic inbox reconcile skipped: %d passes in the last %.0f min; longest run %d passes over %.0f s",
                        self._since, (now - self._summary_at) / 60.0, *self._longest)
            self._summary_at, self._since, self._longest = now, 0, (0, 0.0)

    def passed(self) -> None:
        self._started, self._run, self._stalled = None, 0, False


def recipient(connection):
    """The id of the one Learning Applier that can be addressed now, or None."""
    profiles = {identity: global_profile(connection, identity)["profile"] for identity in global_agent_ids(connection)}
    holders = [identity for identity, profile in profiles.items() if profile["role"]["id"] == "learning-applier"]
    if len(holders) > 1:
        raise DomainError("invalid_configuration", "More than one active learning-applier agent is registered")
    return next((identity for identity in holders if profiles[identity]["scope"].get("global_capabilities")), None)


def _bound(connection):
    return connection.execute("SELECT instance_id,last_sequence FROM agentic_inbox_cursor WHERE consumer=?", (CONSUMER,)).fetchone()


class AgenticInboxBridge:
    def __init__(self, layer, *, clock=time.monotonic):
        self.layer, self.skips = layer, SkipLog(clock)
        self._last_callback_failure = None

    @property
    def last_callback_failure(self):
        """The failure of the last attached pass, None after a good one; only a diagnostic, the cursor decides retries."""
        return self._last_callback_failure and dict(self._last_callback_failure)

    def _cursor(self, uow):
        row = _bound(uow.connection)
        if row is None:
            return 0, False
        if row["instance_id"] != self.layer.instance_id:
            raise DomainError("agentic_instance_mismatch", "Agentic inbox is bound to a different module store")
        return row["last_sequence"], True

    def _changes_after(self, cursor, *, limit):
        batch = self.layer.changes.list(after=cursor, limit=limit)
        if cursor > batch["head"]:
            raise DomainError("agentic_feed_rewound",
                              "Agentic feed is behind the persisted inbox cursor; explicit reconciliation is required")
        return batch

    @staticmethod
    def _result(instance_id, cursor, recipient_id, pending, delivered=0, self_skipped=0):
        state = "recipient_unavailable" if recipient_id is None else "pending" if pending else "idle"
        return {"instance_id": instance_id, "cursor": cursor, "recipient_id": recipient_id,
                "delivered": delivered, "self_skipped": self_skipped, "pending": pending, "state": state}

    def status(self, uow):
        cursor, _ = self._cursor(uow)
        batch = self._changes_after(cursor, limit=1)
        return self._result(self.layer.instance_id, cursor, recipient(uow.connection), bool(batch["changes"]))

    def reconcile(self, uow, *, limit=100):
        """Deliver at most ``limit`` changes in the caller's write transaction, which has to roll back when this raises."""
        uow.require_write()
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise DomainError("validation_error", "Agentic inbox limit must be an integer from 1 to 1000")
        cursor, bound = self._cursor(uow)
        # Checked before any host write, also without a recipient: a restored or foreign feed must fail before draining
        # can append events that happen to fill the missing sequence numbers.
        batch = self._changes_after(cursor, limit=min(100, limit))
        connection = uow.connection
        recipient_id = recipient(connection)
        if not bound:
            connection.execute(
                "INSERT INTO agentic_inbox_cursor(consumer,instance_id,last_sequence,updated_at) VALUES(?,?,0,?)",
                (CONSUMER, self.layer.instance_id, utc_now()))
        if recipient_id is None:
            return self._result(self.layer.instance_id, cursor, None, bool(batch["changes"]))
        counts = {"delivered": 0, "self_skipped": 0}
        while True:
            for change in batch["changes"]:
                if type(change["sequence"]) is not int or change["sequence"] <= cursor:
                    raise DomainError("agentic_feed_invalid", "Agentic changes must be in strict sequence order")
                cursor = change["sequence"]
                own = change["attribution"]["actor_id"] == recipient_id
                if not own:
                    self._deliver(uow, change, recipient_id)
                counts["self_skipped" if own else "delivered"] += 1
                connection.execute("UPDATE agentic_inbox_cursor SET last_sequence=?,updated_at=? WHERE consumer=?",
                                   (cursor, utc_now(), CONSUMER))
            left = limit - sum(counts.values())
            if not batch["has_more"] or left <= 0:
                return self._result(self.layer.instance_id, cursor, recipient_id, batch["has_more"], **counts)
            batch = self._changes_after(cursor, limit=min(100, left))

    def _deliver(self, uow, change, recipient_id):
        change_id, sequence, actor_id = change["change_id"], change["sequence"], change["attribution"]["actor_id"]
        if not uow.connection.execute("SELECT 1 FROM principals WHERE id=?", (actor_id,)).fetchone():
            actor_id = None
        event_id = emit_event(
            uow, project_id=None, source_type=SOURCE, source_id=change_id, source_revision=sequence, actor_id=actor_id,
            event_type=EVENT_TYPE, summary=f"Agentic change {change_id}: {len(change['files'])} changed file(s).",
            required=[recipient_id], visibility={"instance_id": self.layer.instance_id, "change_id": change_id,
                                                 "sequence": sequence, "recipient_id": recipient_id})
        if event_id is None:
            raise DomainError("agentic_delivery_failed", "Agentic change could not be appended to the inbox")

    def visible_reference(self, ctx, row, uow):
        """The change an inbox event names, for the current recipient and the bound store only; otherwise None."""
        if ctx.principal_kind != "agent" or row["project_id"] is not None or row["event_type"] != EVENT_TYPE:
            return None
        try:
            reference = json.loads(row["visibility_json"])
        except (ValueError, TypeError, RecursionError):
            return None
        if not isinstance(reference, dict) or set(reference) != {"instance_id", "change_id", "sequence", "recipient_id"}:
            return None
        instance_id, change_id, sequence = (reference[key] for key in ("instance_id", "change_id", "sequence"))
        if (not isinstance(instance_id, str) or not _INSTANCE.fullmatch(instance_id)
                or not isinstance(change_id, str) or not _CHANGE.fullmatch(change_id) or type(sequence) is not int or sequence < 1
                or (change_id, sequence) != (row["source_id"], row["source_revision"])
                or reference.pop("recipient_id") != ctx.principal_id):
            return None
        bound = _bound(uow.connection)
        if (bound is None or not bound["instance_id"] == instance_id == self.layer.instance_id
                or sequence > bound["last_sequence"] or recipient(uow.connection) != ctx.principal_id):
            return None
        return reference


def _reported(bridge, error):
    """Keep and log a failed step without its text, which may hold paths or file contents."""
    code = getattr(error, "code", None)
    if not isinstance(code, str) or not re.fullmatch(r"[A-Za-z0-9_]{1,80}", code):
        code = "agentic_callback_failed"
    error_type = type(error).__name__[:80]
    bridge._last_callback_failure = {"code": code, "error_type": error_type, "observed_at": utc_now()}
    if code == "lock_timeout":  # Ordinary on a busy installation.
        bridge.skips.skipped(code, error_type)
    else:
        LOG.warning(_FAILED, code, error_type)


def attach_agentic_inbox(runtime, layer, inbox):
    """Hook the bridge into the runtime's nudge pass, once; ``inbox`` is the InboxService or its host adapter."""
    from qorqut.native_chat.nudges import pass_timing

    host, backend = getattr(inbox, "host", inbox), getattr(runtime, "inbox_nudges", None)
    if backend is None:
        raise DomainError("invalid_configuration", "Agentic inbox requires the existing inbox nudge backend")
    attached = [getattr(owner, "agentic_inbox_bridge", None) for owner in (runtime, host)]
    if attached != [None, None]:
        bridge = attached[0]
        if (isinstance(bridge, AgenticInboxBridge) and bridge is attached[1] and bridge.layer is layer
                and getattr(bridge, "_backend", None) is backend
                and backend.before_reconcile is getattr(bridge, "_scan", None) and backend.reconcile is getattr(bridge, "_hook", None)):
            return bridge
        raise DomainError("invalid_configuration", "Conflicting agentic inbox attachment")
    bridge, previous, scanned = AgenticInboxBridge(layer), backend.reconcile, True

    def scan():
        """Runs before the pass opens its write transaction, and never waits for the authoring lock."""
        nonlocal scanned
        try:
            layer.changes.scan(lock_timeout=0)
        except Exception as error:
            scanned = False
            _reported(bridge, error)
        else:
            scanned = True
            bridge.skips.passed()

    def reconcile(uow):
        if previous is not None:
            previous(uow)
        execute, started = uow.connection.execute, time.monotonic()
        execute("SAVEPOINT agentic_inbox_drain")
        try:
            result = bridge.reconcile(uow)
        except Exception as error:
            execute("ROLLBACK TO SAVEPOINT agentic_inbox_drain")
            execute("RELEASE SAVEPOINT agentic_inbox_drain")
            _reported(bridge, error)
            return None
        else:
            execute("RELEASE SAVEPOINT agentic_inbox_drain")
            if scanned:  # Otherwise this pass's failed scan stays the last failure.
                bridge._last_callback_failure = None
            return result
        finally:
            pass_timing().part("agentic drain", time.monotonic() - started)

    bridge._backend, bridge._scan, bridge._hook = backend, scan, reconcile
    host.agentic_inbox_bridge = runtime.agentic_inbox_bridge = bridge
    backend.before_reconcile, backend.reconcile = scan, reconcile
    return bridge
